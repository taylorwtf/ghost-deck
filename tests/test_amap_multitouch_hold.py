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
    """Minimal in-process mock Home Assistant REST API for multi-touch hold tests."""

    def __init__(self):
        self.states = [
            {
                "entity_id": "light.living_room_lr1",
                "state": "on",
                "attributes": {"friendly_name": "Living 1", "brightness": 180},
            },
            {
                "entity_id": "light.living_room_lr2",
                "state": "on",
                "attributes": {"friendly_name": "Living 2", "brightness": 140},
            },
        ]
        self.service_calls = []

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

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                store.service_calls.append({"path": self.path, "body": body})
                self._send_json(200, [])

        return Handler


class TestAmapMultitouchHold(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_multitouch_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_MULTITOUCH\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-multitouch"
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
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        return context, page, page_errors

    def test_overlapping_touch_hold_lamp_then_room_bg_vertex_and_lamp(self):
        context, page, page_errors = self._open_map_page()
        try:
            res = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                    const pressedCount = () => core.wrap.querySelectorAll("g.lamp.press").length;
                    const sheetShown = () => core.el("#sheet").classList.contains("show");

                    const lamp1 = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    const lamp2 = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr2"]');
                    const room = core.svg.querySelector("polygon.room");
                    if (!lamp1 || !lamp2 || !room) {
                        throw new Error("Missing expected SVG elements");
                    }

                    const dispatch = (target, type, opts) => {
                        target.dispatchEvent(new PointerEvent(type, Object.assign({
                            bubbles: true,
                            cancelable: true,
                            pointerType: "touch",
                            button: 0,
                        }, opts || {})));
                    };

                    // 1) Lamp touch followed by room touch
                    dispatch(lamp1, "pointerdown", { pointerId: 11, clientX: 200, clientY: 200 });
                    const pressAfterLamp1 = lamp1.classList.contains("press");
                    dispatch(room, "pointerdown", { pointerId: 12, clientX: 240, clientY: 240 });
                    const pressAfterRoomDown = pressedCount();
                    await wait(560);
                    const afterRoomWait = {
                        pressed: pressedCount(),
                        sheetShown: sheetShown(),
                        sheetE: core.sheetE,
                    };
                    dispatch(room, "pointerup", { pointerId: 12, clientX: 240, clientY: 240 });
                    dispatch(lamp1, "pointerup", { pointerId: 11, clientX: 200, clientY: 200 });
                    core.closeSheet();

                    // 2) Lamp touch followed by background SVG touch
                    dispatch(lamp1, "pointerdown", { pointerId: 21, clientX: 200, clientY: 200 });
                    dispatch(core.svg, "pointerdown", { pointerId: 22, clientX: 20, clientY: 20 });
                    const pressAfterBgDown = pressedCount();
                    await wait(560);
                    const afterBgWait = {
                        pressed: pressedCount(),
                        sheetShown: sheetShown(),
                        sheetE: core.sheetE,
                    };
                    dispatch(core.svg, "pointerup", { pointerId: 22, clientX: 20, clientY: 20 });
                    dispatch(lamp1, "pointerup", { pointerId: 21, clientX: 200, clientY: 200 });

                    // 3) Edit mode: lamp touch followed by vertex touch
                    core.setEdit(true);
                    const vtx = core.svg.querySelector("rect.vtx");
                    if (!vtx) throw new Error("Missing rect.vtx in edit mode");
                    const lamp1Edit = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    dispatch(lamp1Edit, "pointerdown", { pointerId: 31, clientX: 200, clientY: 200 });
                    dispatch(vtx, "pointerdown", { pointerId: 32, clientX: 300, clientY: 300 });
                    const pressAfterVtxDown = pressedCount();
                    await wait(560);
                    const afterVtxWait = {
                        pressed: pressedCount(),
                        sheetShown: sheetShown(),
                        sheetE: core.sheetE,
                    };
                    dispatch(vtx, "pointerup", { pointerId: 32, clientX: 300, clientY: 300 });
                    dispatch(lamp1Edit, "pointerup", { pointerId: 31, clientX: 200, clientY: 200 });
                    core.setEdit(false);

                    // 4) Lamp 1 touch followed by Lamp 2 touch (Lamp 1 pointerup must not cancel Lamp 2)
                    const l1Live = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    const l2Live = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr2"]');
                    dispatch(l1Live, "pointerdown", { pointerId: 41, clientX: 200, clientY: 200 });
                    dispatch(l2Live, "pointerdown", { pointerId: 42, clientX: 260, clientY: 200 });
                    const lamp1PressedAfterLamp2 = l1Live.classList.contains("press");
                    const lamp2PressedAfterLamp2 = l2Live.classList.contains("press");
                    // Releasing pointer 41 must be ignored because pointer 42 is active
                    dispatch(l1Live, "pointerup", { pointerId: 41, clientX: 200, clientY: 200 });
                    const lamp2StillPressedAfterP1Up = l2Live.classList.contains("press");
                    await wait(560);
                    const afterLamp2Hold = {
                        pressed: pressedCount(),
                        sheetShown: sheetShown(),
                        sheetE: core.sheetE,
                        actIsNull: core.act === null,
                    };
                    dispatch(l2Live, "pointerup", { pointerId: 42, clientX: 260, clientY: 200 });

                    return {
                        pressAfterLamp1,
                        pressAfterRoomDown,
                        afterRoomWait,
                        pressAfterBgDown,
                        afterBgWait,
                        pressAfterVtxDown,
                        afterVtxWait,
                        lamp1PressedAfterLamp2,
                        lamp2PressedAfterLamp2,
                        lamp2StillPressedAfterP1Up,
                        afterLamp2Hold,
                    };
                }"""
            )
            self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
            self.assertTrue(res["pressAfterLamp1"])
            self.assertEqual(res["pressAfterRoomDown"], 0)
            self.assertEqual(res["afterRoomWait"]["pressed"], 0)
            self.assertFalse(res["afterRoomWait"]["sheetShown"])
            self.assertEqual(res["pressAfterBgDown"], 0)
            self.assertEqual(res["afterBgWait"]["pressed"], 0)
            self.assertFalse(res["afterBgWait"]["sheetShown"])
            self.assertEqual(res["pressAfterVtxDown"], 0)
            self.assertEqual(res["afterVtxWait"]["pressed"], 0)
            self.assertFalse(res["afterVtxWait"]["sheetShown"])
            self.assertFalse(res["lamp1PressedAfterLamp2"])
            self.assertTrue(res["lamp2PressedAfterLamp2"])
            self.assertTrue(res["lamp2StillPressedAfterP1Up"])
            self.assertEqual(res["afterLamp2Hold"]["pressed"], 0)
            self.assertTrue(res["afterLamp2Hold"]["sheetShown"])
            self.assertEqual(res["afterLamp2Hold"]["sheetE"], "light.living_room_lr2")
            self.assertTrue(res["afterLamp2Hold"]["actIsNull"])
        finally:
            context.close()

    def test_single_hold_clears_press_and_mismatched_pointer_ignored(self):
        context, page, page_errors = self._open_map_page()
        try:
            res = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                    const lamp = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');

                    // Start touch hold with pointerId 50
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 50,
                        pointerType: "touch",
                        clientX: 200,
                        clientY: 200,
                    }));

                    // Mismatched pointerId move far away must NOT arm/move or cancel hold
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 99,
                        pointerType: "touch",
                        clientX: 400,
                        clientY: 400,
                    }));
                    const movedAfterMismatch = core.act && core.act.moved;

                    // Wait for 480ms hold to fire
                    await wait(560);
                    const pressedAfterHold = core.wrap.querySelectorAll("g.lamp.press").length;
                    const sheetShown = core.el("#sheet").classList.contains("show");
                    const sheetE = core.sheetE;

                    lamp.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 50,
                        pointerType: "touch",
                        clientX: 200,
                        clientY: 200,
                    }));

                    return {
                        movedAfterMismatch,
                        pressedAfterHold,
                        sheetShown,
                        sheetE,
                    };
                }"""
            )
            self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
            self.assertFalse(res["movedAfterMismatch"])
            self.assertEqual(res["pressedAfterHold"], 0)
            self.assertTrue(res["sheetShown"])
            self.assertEqual(res["sheetE"], "light.living_room_lr1")
        finally:
            context.close()

    def test_second_touch_interrupts_brightness_drag_and_cleans_ring(self):
        context, page, page_errors = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const calls = [];
                    core.turnOn = (e, pct) => calls.push(["turnOn", e, pct]);
                    core.call = (svc, data) => calls.push(["call", svc, data]);

                    const lamp = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 60,
                        pointerType: "touch",
                        clientX: 300,
                        clientY: 300,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 60,
                        pointerType: "touch",
                        clientX: 300,
                        clientY: 240,
                    }));
                    const ringOnBefore = core.ringOn;
                    const dragArcsBefore = core.gLamps.querySelectorAll(".dragarc").length;

                    // Second touch on background interrupts brightness drag
                    core.svg.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 61,
                        pointerType: "touch",
                        clientX: 50,
                        clientY: 50,
                    }));
                    const ringOnAfter = core.ringOn;
                    const ringPctAfter = core.ringPct;
                    const dragArcsAfter = core.gLamps.querySelectorAll(".dragarc").length;
                    const pressedAfter = core.wrap.querySelectorAll("g.lamp.press").length;

                    // Releasing pointer 60 must be ignored and must not commit brightness
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 60,
                        pointerType: "touch",
                        clientX: 300,
                        clientY: 240,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 61,
                        pointerType: "touch",
                        clientX: 50,
                        clientY: 50,
                    }));

                    return {
                        ringOnBefore,
                        dragArcsBefore,
                        ringOnAfter,
                        ringPctAfter,
                        dragArcsAfter,
                        pressedAfter,
                        calls,
                    };
                }"""
            )
            self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
            self.assertTrue(res["ringOnBefore"])
            self.assertGreaterEqual(res["dragArcsBefore"], 1)
            self.assertFalse(res["ringOnAfter"])
            self.assertIsNone(res["ringPctAfter"])
            self.assertEqual(res["dragArcsAfter"], 0)
            self.assertEqual(res["pressedAfter"], 0)
            self.assertEqual(res["calls"], [])
        finally:
            context.close()

    def test_destroy_clears_pending_hold_and_guards_sheet_and_name(self):
        context, page, page_errors = self._open_map_page()
        try:
            res = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

                    // Direct guards on nameFor and openLightSheet
                    const badNames = [
                        core.nameFor(null),
                        core.nameFor(undefined),
                        core.nameFor(""),
                        core.nameFor(123),
                    ];
                    const prevSheetE = core.sheetE;
                    core.openLightSheet(null);
                    core.openLightSheet(undefined);
                    core.openLightSheet("");
                    const sheetStillClosed = !core.el("#sheet").classList.contains("show");
                    const sheetEUnchanged = core.sheetE === prevSheetE;

                    // Pending touch hold cleared by destroy()
                    const lamp = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 70,
                        pointerType: "touch",
                        clientX: 200,
                        clientY: 200,
                    }));
                    core.destroy();
                    const actAfterDestroy = core.act;
                    const pressAfterDestroy = core.wrap.querySelectorAll("g.lamp.press").length;
                    await wait(560);
                    const sheetAfterWait = core.el("#sheet").classList.contains("show");

                    return {
                        badNames,
                        sheetStillClosed,
                        sheetEUnchanged,
                        actAfterDestroy,
                        pressAfterDestroy,
                        sheetAfterWait,
                    };
                }"""
            )
            self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
            self.assertEqual(res["badNames"], ["", "", "", ""])
            self.assertTrue(res["sheetStillClosed"])
            self.assertTrue(res["sheetEUnchanged"])
            self.assertIsNone(res["actAfterDestroy"])
            self.assertEqual(res["pressAfterDestroy"], 0)
            self.assertFalse(res["sheetAfterWait"])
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
        self.assertIsNone(re.search(r"\bAbortController\b", scanned), "AbortController is not supported in Chrome 56")


if __name__ == "__main__":
    unittest.main()
