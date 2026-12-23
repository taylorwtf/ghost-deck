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


class MockHAStateServer:
    """Minimal in-process mock Home Assistant REST API for map wheel-zoom tests."""

    def __init__(self):
        self.states = [
            {
                "entity_id": "light.living_room_lr1",
                "state": "on",
                "attributes": {"friendly_name": "Living 1", "brightness": 180},
            }
        ]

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
                    self._send_json(200, store.states)
                    return
                self._send_json(404, {"message": "Not found"})

        return Handler


class TestAmapWheelZoom(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_wheel_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_WHEEL\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-wheel"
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

    def _open_map_page(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        return context, page

    def test_interior_wheel_zoom_anchors_cursor_world_point(self):
        context, page = self._open_map_page()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const rect = core.svg.getBoundingClientRect();
                    const clientX = Math.round(rect.left + rect.width * 0.65);
                    const clientY = Math.round(rect.top + rect.height * 0.35);

                    const steps = [];
                    for (const deltaY of [-100, -100, 100, 100, 100]) {
                        const beforeWorld = core.toWorld({ clientX, clientY });
                        const ev = new WheelEvent("wheel", {
                            bubbles: true,
                            cancelable: true,
                            clientX,
                            clientY,
                            deltaY,
                        });
                        core.svg.dispatchEvent(ev);
                        const afterWorld = core.toWorld({ clientX, clientY });
                        steps.push({
                            deltaY,
                            defaultPrevented: ev.defaultPrevented,
                            dx: Math.abs(afterWorld.x - beforeWorld.x),
                            dy: Math.abs(afterWorld.y - beforeWorld.y),
                            vb: Object.assign({}, core.VB),
                        });
                    }
                    return steps;
                }"""
            )
            for step in result:
                self.assertTrue(step["defaultPrevented"])
                self.assertLess(step["dx"], 1e-4, f"cursor world x drifted on deltaY={step['deltaY']}: {step}")
                self.assertLess(step["dy"], 1e-4, f"cursor world y drifted on deltaY={step['deltaY']}: {step}")
                self.assertGreaterEqual(step["vb"]["w"], 320)
                self.assertLessEqual(step["vb"]["w"], 3200)
        finally:
            context.close()

    def test_clamping_transitions_anchor_cursor_without_jump(self):
        context, page = self._open_map_page()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const rect = core.svg.getBoundingClientRect();
                    const clientX = Math.round(rect.left + rect.width * 0.72);
                    const clientY = Math.round(rect.top + rect.height * 0.42);

                    // Transition 3000 -> 3200 (upper clamp)
                    core.VB = { x: -25, y: -25, w: 3000, h: 3000 * core.BASE.h / core.BASE.w };
                    core.applyVB();
                    const beforeUpper = core.toWorld({ clientX, clientY });
                    const evUpper = new WheelEvent("wheel", {
                        bubbles: true,
                        cancelable: true,
                        clientX,
                        clientY,
                        deltaY: 120,
                    });
                    core.svg.dispatchEvent(evUpper);
                    const afterUpper = core.toWorld({ clientX, clientY });
                    const upperVB = Object.assign({}, core.VB);

                    // Transition 340 -> 320 (lower clamp)
                    core.VB = { x: 100, y: 80, w: 340, h: 340 * core.BASE.h / core.BASE.w };
                    core.applyVB();
                    const beforeLower = core.toWorld({ clientX, clientY });
                    const evLower = new WheelEvent("wheel", {
                        bubbles: true,
                        cancelable: true,
                        clientX,
                        clientY,
                        deltaY: -120,
                    });
                    core.svg.dispatchEvent(evLower);
                    const afterLower = core.toWorld({ clientX, clientY });
                    const lowerVB = Object.assign({}, core.VB);

                    return {
                        upper: {
                            defaultPrevented: evUpper.defaultPrevented,
                            dx: Math.abs(afterUpper.x - beforeUpper.x),
                            dy: Math.abs(afterUpper.y - beforeUpper.y),
                            vb: upperVB,
                        },
                        lower: {
                            defaultPrevented: evLower.defaultPrevented,
                            dx: Math.abs(afterLower.x - beforeLower.x),
                            dy: Math.abs(afterLower.y - beforeLower.y),
                            vb: lowerVB,
                        },
                    };
                }"""
            )
            self.assertTrue(result["upper"]["defaultPrevented"])
            self.assertEqual(result["upper"]["vb"]["w"], 3200)
            self.assertLess(result["upper"]["dx"], 1e-4, f"upper clamp x jumped: {result['upper']}")
            self.assertLess(result["upper"]["dy"], 1e-4, f"upper clamp y jumped: {result['upper']}")

            self.assertTrue(result["lower"]["defaultPrevented"])
            self.assertEqual(result["lower"]["vb"]["w"], 320)
            self.assertLess(result["lower"]["dx"], 1e-4, f"lower clamp x jumped: {result['lower']}")
            self.assertLess(result["lower"]["dy"], 1e-4, f"lower clamp y jumped: {result['lower']}")
        finally:
            context.close()

    def test_repeated_ticks_at_bounds_and_zero_delta_do_not_drift_or_redraw(self):
        context, page = self._open_map_page()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const rect = core.svg.getBoundingClientRect();
                    const clientX = rect.left + rect.width * 0.8;
                    const clientY = rect.top + rect.height * 0.2;

                    const origToWorld = core.toWorld.bind(core);
                    const origApplyVB = core.applyVB.bind(core);
                    let toWorldCalls = 0;
                    let applyVBCalls = 0;
                    core.toWorld = (ev) => { toWorldCalls += 1; return origToWorld(ev); };
                    core.applyVB = () => { applyVBCalls += 1; return origApplyVB(); };

                    function runCase(initW, deltaY, count) {
                        core.VB = { x: -25, y: -25, w: initW, h: initW * core.BASE.h / core.BASE.w };
                        origApplyVB();
                        const before = Object.assign({}, core.VB);
                        toWorldCalls = 0;
                        applyVBCalls = 0;
                        let allPrevented = true;
                        for (let i = 0; i < count; i++) {
                            const ev = new WheelEvent("wheel", {
                                bubbles: true,
                                cancelable: true,
                                clientX,
                                clientY,
                                deltaY,
                            });
                            core.svg.dispatchEvent(ev);
                            if (!ev.defaultPrevented) allPrevented = false;
                        }
                        return {
                            before,
                            after: Object.assign({}, core.VB),
                            toWorldCalls,
                            applyVBCalls,
                            allPrevented,
                        };
                    }

                    return {
                        atMaxOut: runCase(3200, 120, 20),
                        atMinIn: runCase(320, -120, 20),
                        zeroDelta: runCase(1400, 0, 5),
                    };
                }"""
            )
            for name in ("atMaxOut", "atMinIn", "zeroDelta"):
                case = result[name]
                self.assertTrue(case["allPrevented"], f"{name} did not call preventDefault()")
                self.assertEqual(case["after"], case["before"], f"{name} drifted VB: {case}")
                self.assertEqual(case["toWorldCalls"], 0, f"{name} should skip toWorld()")
                self.assertEqual(case["applyVBCalls"], 0, f"{name} should skip applyVB()")
        finally:
            context.close()

    def test_degenerate_prev_width_and_home_reset_preserved(self):
        context, page = self._open_map_page()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const rect = core.svg.getBoundingClientRect();
                    const clientX = rect.left + rect.width * 0.5;
                    const clientY = rect.top + rect.height * 0.5;

                    const invalidChecks = [];
                    for (const badW of [0, -100, NaN]) {
                        core.VB = { x: 10, y: 20, w: badW, h: 850 };
                        const ev = new WheelEvent("wheel", {
                            bubbles: true,
                            cancelable: true,
                            clientX,
                            clientY,
                            deltaY: 120,
                        });
                        core.svg.dispatchEvent(ev);
                        invalidChecks.push({
                            badW: Number.isNaN(badW) ? "NaN" : badW,
                            defaultPrevented: ev.defaultPrevented,
                            x: core.VB.x,
                            y: core.VB.y,
                        });
                    }

                    // Verify dblclick and #bHome still reset to BASE
                    core.VB = { x: 250, y: 120, w: 700, h: 425 };
                    core.applyVB();
                    core.svg.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
                    const afterDblClick = Object.assign({}, core.VB);

                    core.VB = { x: 250, y: 120, w: 700, h: 425 };
                    core.applyVB();
                    document.querySelector("#bHome").click();
                    const afterHome = Object.assign({}, core.VB);

                    return {
                        invalidChecks,
                        base: Object.assign({}, core.BASE),
                        afterDblClick,
                        afterHome,
                    };
                }"""
            )
            for chk in result["invalidChecks"]:
                self.assertTrue(chk["defaultPrevented"])
                self.assertEqual(chk["x"], 10)
                self.assertEqual(chk["y"], 20)
            self.assertEqual(result["afterDblClick"], result["base"])
            self.assertEqual(result["afterHome"], result["base"])
        finally:
            context.close()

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


if __name__ == "__main__":
    unittest.main()
