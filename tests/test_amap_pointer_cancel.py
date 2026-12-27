import json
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
    """Minimal in-process mock Home Assistant REST API for pointercancel tests."""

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
                "light.living_room_lr2": {
                    "entity_id": "light.living_room_lr2",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Living 2",
                        "supported_color_modes": ["brightness"],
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


class TestAmapPointerCancel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_pcancel_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_PCANCEL\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-pcancel"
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

    def _open_map_page(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            "() => Boolean(window.amap && window.amap.core && window.amap.core.svg "
            "&& window.amap.core.states && window.amap.core.states['light.living_room_lr1'])"
        )
        return context, page

    def test_pointercancel_on_live_lamp_tap_does_not_toggle_or_open_sheet(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const x = r.left + r.width / 2;
                    const y = r.top + r.height / 2;

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        button: 0,
                        pointerId: 1,
                        pointerType: "touch",
                        clientX: x,
                        clientY: y,
                    }));
                    const pressedDuring = lamp.classList.contains("press");
                    const activeId = core.act ? core.act.pointerId : null;

                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 1,
                        pointerType: "touch",
                        clientX: x,
                        clientY: y,
                    }));

                    return {
                        pressedDuring,
                        activeId,
                        actAfter: core.act,
                        pressedAfter: lamp.classList.contains("press"),
                        sheetOpenImmediately: core.el("#sheet").classList.contains("show"),
                    };
                }"""
            )
            self.assertTrue(res["pressedDuring"])
            self.assertEqual(res["activeId"], 1)
            self.assertIsNone(res["actAfter"])
            self.assertFalse(res["pressedAfter"])
            self.assertFalse(res["sheetOpenImmediately"])

            # Wait past the 480ms long-press timer to confirm a.hold was canceled
            page.wait_for_timeout(600)
            sheet_after_wait = page.evaluate(
                '() => window.amap.core.el("#sheet").classList.contains("show")'
            )
            self.assertFalse(sheet_after_wait)
            self.assertEqual(self.mock_ha_store.get_calls(), [])
        finally:
            context.close()

    def test_pointercancel_on_room_and_edit_lamp_tap_does_not_open_sheet_or_select(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const room = core.svg.querySelector("polygon.room");
                    const rr = room.getBoundingClientRect();
                    const rx = rr.left + rr.width / 2;
                    const ry = rr.top + rr.height / 2;

                    // Live mode room tap canceled
                    room.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 2, pointerType: "touch", clientX: rx, clientY: ry,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 2, pointerType: "touch", clientX: rx, clientY: ry,
                    }));
                    const liveRoomSheet = core.el("#sheet").classList.contains("show");

                    // Edit mode lamp tap and room tap canceled
                    core.setEdit(true);
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const lr = lamp.getBoundingClientRect();
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 3, pointerType: "touch",
                        clientX: lr.left + lr.width / 2, clientY: lr.top + lr.height / 2,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 3, pointerType: "touch",
                        clientX: lr.left + lr.width / 2, clientY: lr.top + lr.height / 2,
                    }));
                    const editLampSheet = core.el("#sheet").classList.contains("show");

                    const editRoom = core.svg.querySelector("polygon.room");
                    const err = editRoom.getBoundingClientRect();
                    editRoom.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 4, pointerType: "touch",
                        clientX: err.left + err.width / 2, clientY: err.top + err.height / 2,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 4, pointerType: "touch",
                        clientX: err.left + err.width / 2, clientY: err.top + err.height / 2,
                    }));
                    const editSelected = core.selected;

                    return { liveRoomSheet, editLampSheet, editSelected, act: core.act };
                }"""
            )
            self.assertFalse(res["liveRoomSheet"])
            self.assertFalse(res["editLampSheet"])
            self.assertIsNone(res["editSelected"])
            self.assertIsNone(res["act"])
            self.assertEqual(self.mock_ha_store.get_calls(), [])
        finally:
            context.close()

    def test_pointercancel_during_brightness_drag_clears_ring_without_ha_calls(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveHint = core.el("#hint").textContent;
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const sx = r.left + r.width / 2;
                    const sy = r.top + r.height / 2;

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 10, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    for (let i = 1; i <= 15; i++) {
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true,
                            pointerId: 10, pointerType: "touch",
                            clientX: sx, clientY: sy - i * 3,
                        }));
                    }
                    const modeDuring = core.act ? core.act.mode : null;
                    const ringOnDuring = core.ringOn;
                    const ringPctDuring = core.ringPct;
                    const dragArcsDuring = core.gLamps.querySelectorAll(".dragarc").length;

                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 10, pointerType: "touch",
                        clientX: sx, clientY: sy - 45,
                    }));

                    return {
                        liveHint,
                        modeDuring,
                        ringOnDuring,
                        ringPctDuring,
                        dragArcsDuring,
                        actAfter: core.act,
                        ringOnAfter: core.ringOn,
                        ringPctAfter: core.ringPct,
                        dragArcsAfter: core.gLamps.querySelectorAll(".dragarc").length,
                        hintAfter: core.el("#hint").textContent,
                        pressedAfter: core.wrap.querySelectorAll("g.lamp.press").length,
                    };
                }"""
            )
            self.assertEqual(res["modeDuring"], "bright")
            self.assertTrue(res["ringOnDuring"])
            self.assertIsNotNone(res["ringPctDuring"])
            self.assertGreater(res["dragArcsDuring"], 0)
            self.assertIsNone(res["actAfter"])
            self.assertFalse(res["ringOnAfter"])
            self.assertIsNone(res["ringPctAfter"])
            self.assertEqual(res["dragArcsAfter"], 0)
            self.assertEqual(res["hintAfter"], res["liveHint"])
            self.assertEqual(res["pressedAfter"], 0)

            page.wait_for_timeout(200)
            self.assertEqual(self.mock_ha_store.get_calls(), [])
        finally:
            context.close()

    def test_pointercancel_during_vertex_drag_reverts_layout_without_saving(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    const editHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const initialLayout = JSON.stringify(core.L);
                    const undoHiddenBefore = core.el("#bUndo").classList.contains("hide");

                    const vtx = core.svg.querySelector("rect.vtx");
                    const vr = vtx.getBoundingClientRect();
                    const sx = vr.left + vr.width / 2;
                    const sy = vr.top + vr.height / 2;

                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 20, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 20, pointerType: "touch",
                        clientX: sx + 40, clientY: sy + 40,
                    }));

                    const pushedDuring = Boolean(core.act && core.act.pushed);
                    const mutatedDuring = JSON.stringify(core.L) !== initialLayout;
                    const undoHiddenDuring = core.el("#bUndo").classList.contains("hide");

                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 20, pointerType: "touch",
                        clientX: sx + 40, clientY: sy + 40,
                    }));

                    const afterFirstCancel = {
                        act: core.act,
                        layoutRestored: JSON.stringify(core.L) === initialLayout,
                        guidesCount: core.gGuides.children.length,
                        hint: core.el("#hint").textContent,
                        saveCalls,
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                    };

                    // Now push a prior undo entry, start a vertex drag, and cancel it:
                    // #bUndo should remain visible with undoStack.length === 1.
                    core.pushUndo();
                    const vtx2 = core.svg.querySelector("rect.vtx");
                    const vr2 = vtx2.getBoundingClientRect();
                    const sx2 = vr2.left + vr2.width / 2;
                    const sy2 = vr2.top + vr2.height / 2;
                    vtx2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 21, pointerType: "touch",
                        clientX: sx2, clientY: sy2,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 21, pointerType: "touch",
                        clientX: sx2 + 40, clientY: sy2 + 40,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 21, pointerType: "touch",
                        clientX: sx2 + 40, clientY: sy2 + 40,
                    }));

                    return {
                        editHint,
                        undoHiddenBefore,
                        pushedDuring,
                        mutatedDuring,
                        undoHiddenDuring,
                        afterFirstCancel,
                        undoLenAfterSecond: core.undoStack.length,
                        undoHiddenAfterSecond: core.el("#bUndo").classList.contains("hide"),
                        saveCallsAfterSecond: saveCalls,
                    };
                }"""
            )
            self.assertTrue(res["undoHiddenBefore"])
            self.assertTrue(res["pushedDuring"])
            self.assertTrue(res["mutatedDuring"])
            self.assertFalse(res["undoHiddenDuring"])

            first = res["afterFirstCancel"]
            self.assertIsNone(first["act"])
            self.assertTrue(first["layoutRestored"])
            self.assertEqual(first["guidesCount"], 0)
            self.assertEqual(first["hint"], res["editHint"])
            self.assertEqual(first["saveCalls"], 0)
            self.assertEqual(first["undoLen"], 0)
            self.assertTrue(first["undoHidden"])

            self.assertEqual(res["undoLenAfterSecond"], 1)
            self.assertFalse(res["undoHiddenAfterSecond"])
            self.assertEqual(res["saveCallsAfterSecond"], 0)
        finally:
            context.close()

    def test_pointercancel_during_lamp_move_reverts_position_without_saving(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    const editHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };

                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const sx = r.left + r.width / 2;
                    const sy = r.top + r.height / 2;

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 30, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 30, pointerType: "touch",
                        clientX: sx + 80, clientY: sy + 60,
                    }));
                    const modeDuring = core.act ? core.act.mode : null;
                    const pushedDuring = Boolean(core.act && core.act.pushed);
                    const duringPos = { x: light.x, y: light.y };

                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 30, pointerType: "touch",
                        clientX: sx + 80, clientY: sy + 60,
                    }));

                    const lightAfter = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return {
                        editHint,
                        before,
                        modeDuring,
                        pushedDuring,
                        duringPos,
                        afterPos: { x: lightAfter.x, y: lightAfter.y },
                        actAfter: core.act,
                        hintAfter: core.el("#hint").textContent,
                        saveCalls,
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                    };
                }"""
            )
            self.assertEqual(res["modeDuring"], "move")
            self.assertTrue(res["pushedDuring"])
            self.assertNotEqual(res["duringPos"], res["before"])
            self.assertEqual(res["afterPos"], res["before"])
            self.assertIsNone(res["actAfter"])
            self.assertEqual(res["hintAfter"], res["editHint"])
            self.assertEqual(res["saveCalls"], 0)
            self.assertEqual(res["undoLen"], 0)
            self.assertTrue(res["undoHidden"])
        finally:
            context.close()

    def test_mismatched_pointer_id_ignored_during_active_gestures(self):
        context, page = self._open_map_page()
        try:
            # 1) Brightness drag ignores secondary pointer move/cancel/up, then commits on primary pointerup
            bright = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const sx = r.left + r.width / 2;
                    const sy = r.top + r.height / 2;

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 40, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    for (let i = 1; i <= 10; i++) {
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true,
                            pointerId: 40, pointerType: "touch",
                            clientX: sx, clientY: sy - i * 3,
                        }));
                    }
                    const pctBeforeOther = core.ringPct;

                    // Secondary pointerId 99 sends move, cancel, and up — all must be ignored
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 99, pointerType: "touch",
                        clientX: sx, clientY: sy + 300,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 99, pointerType: "touch",
                        clientX: sx, clientY: sy + 300,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 99, pointerType: "touch",
                        clientX: sx, clientY: sy + 300,
                    }));

                    const stillActive = Boolean(core.act && core.act.pointerId === 40);
                    const pctAfterOther = core.ringPct;
                    const ringStillOn = core.ringOn;

                    // Primary pointerId 40 completes normally
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 40, pointerType: "touch",
                        clientX: sx, clientY: sy - 30,
                    }));

                    return {
                        pctBeforeOther,
                        stillActive,
                        pctAfterOther,
                        ringStillOn,
                        actAfterPrimaryUp: core.act,
                        ringOnAfterPrimaryUp: core.ringOn,
                    };
                }"""
            )
            self.assertTrue(bright["stillActive"])
            self.assertEqual(bright["pctAfterOther"], bright["pctBeforeOther"])
            self.assertTrue(bright["ringStillOn"])
            self.assertIsNone(bright["actAfterPrimaryUp"])
            self.assertFalse(bright["ringOnAfterPrimaryUp"])

            # Wait briefly for the turn_on call from primary pointerup
            deadline = time.time() + 3.0
            calls = []
            while time.time() < deadline:
                calls = self.mock_ha_store.get_calls()
                if calls:
                    break
                time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["service"], "turn_on")

            # 2) Edit-mode lamp move ignores secondary pointer move/cancel/up, then commits on primary pointerup
            move = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const sx = r.left + r.width / 2;
                    const sy = r.top + r.height / 2;

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 41, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 41, pointerType: "touch",
                        clientX: sx + 60, clientY: sy + 40,
                    }));
                    const posAfterPrimaryMove = { x: light.x, y: light.y };

                    // Secondary pointerId 98 sends move, cancel, up — all must be ignored
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 98, pointerType: "touch",
                        clientX: sx - 200, clientY: sy - 200,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true,
                        pointerId: 98, pointerType: "touch",
                        clientX: sx - 200, clientY: sy - 200,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 98, pointerType: "touch",
                        clientX: sx - 200, clientY: sy - 200,
                    }));

                    const stillActive = Boolean(core.act && core.act.pointerId === 41);
                    const posAfterOther = { x: light.x, y: light.y };
                    const saveCallsBeforePrimaryUp = saveCalls;

                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 41, pointerType: "touch",
                        clientX: sx + 60, clientY: sy + 40,
                    }));

                    return {
                        stillActive,
                        posAfterPrimaryMove,
                        posAfterOther,
                        saveCallsBeforePrimaryUp,
                        saveCallsAfterPrimaryUp: saveCalls,
                        actAfter: core.act,
                    };
                }"""
            )
            self.assertTrue(move["stillActive"])
            self.assertEqual(move["posAfterOther"], move["posAfterPrimaryMove"])
            self.assertEqual(move["saveCallsBeforePrimaryUp"], 0)
            self.assertEqual(move["saveCallsAfterPrimaryUp"], 1)
            self.assertIsNone(move["actAfter"])
        finally:
            context.close()

    def test_escape_and_done_during_vertex_and_lamp_drag_cancel_and_revert(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    function runDragAndExit(kind, exitVia, pid) {
                        core.setEdit(true);
                        const initialLayout = JSON.stringify(core.L);
                        const target = kind === "vtx"
                            ? core.svg.querySelector("rect.vtx")
                            : core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                        const r = target.getBoundingClientRect();
                        const sx = r.left + r.width / 2;
                        const sy = r.top + r.height / 2;

                        target.dispatchEvent(new PointerEvent("pointerdown", {
                            bubbles: true, cancelable: true, button: 0,
                            pointerId: pid, pointerType: "touch",
                            clientX: sx, clientY: sy,
                        }));
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true,
                            pointerId: pid, pointerType: "touch",
                            clientX: sx + 50, clientY: sy + 40,
                        }));
                        const pushedDuring = Boolean(core.act && core.act.pushed);
                        const mutatedDuring = JSON.stringify(core.L) !== initialLayout;
                        const savesBeforeExit = saveCalls;

                        if (exitVia === "escape") {
                            document.dispatchEvent(new KeyboardEvent("keydown", {
                                key: "Escape", bubbles: true, cancelable: true,
                            }));
                        } else {
                            core.el("#bDone").click();
                        }

                        const afterExit = {
                            edit: core.EDIT,
                            act: core.act,
                            layoutRestored: JSON.stringify(core.L) === initialLayout,
                            hint: core.el("#hint").textContent,
                            guides: core.gGuides.children.length,
                            undoLen: core.undoStack.length,
                            undoHidden: core.el("#bUndo").classList.contains("hide"),
                            saveDelta: saveCalls - savesBeforeExit,
                        };

                        // Subsequent pointermove and pointerup from the aborted gesture must be no-ops
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true,
                            pointerId: pid, pointerType: "touch",
                            clientX: sx + 120, clientY: sy + 90,
                        }));
                        core.svg.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true, cancelable: true,
                            pointerId: pid, pointerType: "touch",
                            clientX: sx + 120, clientY: sy + 90,
                        }));

                        return {
                            pushedDuring,
                            mutatedDuring,
                            afterExit,
                            afterTrailingEvents: {
                                edit: core.EDIT,
                                act: core.act,
                                layoutRestored: JSON.stringify(core.L) === initialLayout,
                                hint: core.el("#hint").textContent,
                                saveDelta: saveCalls - savesBeforeExit,
                            },
                        };
                    }

                    return {
                        liveHint,
                        vtxEscape: runDragAndExit("vtx", "escape", 50),
                        lampEscape: runDragAndExit("lamp", "escape", 51),
                        vtxDone: runDragAndExit("vtx", "done", 52),
                        lampDone: runDragAndExit("lamp", "done", 53),
                    };
                }"""
            )
            for key in ("vtxEscape", "lampEscape", "vtxDone", "lampDone"):
                case = res[key]
                self.assertTrue(case["pushedDuring"], key)
                self.assertTrue(case["mutatedDuring"], key)
                self.assertFalse(case["afterExit"]["edit"], key)
                self.assertIsNone(case["afterExit"]["act"], key)
                self.assertTrue(case["afterExit"]["layoutRestored"], key)
                self.assertEqual(case["afterExit"]["hint"], res["liveHint"], key)
                self.assertEqual(case["afterExit"]["guides"], 0, key)
                self.assertEqual(case["afterExit"]["undoLen"], 0, key)
                self.assertTrue(case["afterExit"]["undoHidden"], key)
                self.assertEqual(case["afterExit"]["saveDelta"], 0, key)

                self.assertFalse(case["afterTrailingEvents"]["edit"], key)
                self.assertIsNone(case["afterTrailingEvents"]["act"], key)
                self.assertTrue(case["afterTrailingEvents"]["layoutRestored"], key)
                self.assertEqual(case["afterTrailingEvents"]["hint"], res["liveHint"], key)
                self.assertEqual(case["afterTrailingEvents"]["saveDelta"], 0, key)
        finally:
            context.close()

    def test_set_edit_true_cancels_live_brightness_drag_and_touch_hold(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const sx = r.left + r.width / 2;
                    const sy = r.top + r.height / 2;

                    // 1) Brightness drag canceled when entering edit mode
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 60, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    for (let i = 1; i <= 12; i++) {
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true,
                            pointerId: 60, pointerType: "touch",
                            clientX: sx, clientY: sy - i * 3,
                        }));
                    }
                    const ringOnBefore = core.ringOn;
                    core.setEdit(true);
                    const editHint = core.el("#hint").textContent;
                    const afterBrightEdit = {
                        ringOnBefore,
                        act: core.act,
                        ringOn: core.ringOn,
                        ringPct: core.ringPct,
                        dragArcs: core.gLamps.querySelectorAll(".dragarc").length,
                        hint: core.el("#hint").textContent,
                    };
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 60, pointerType: "touch",
                        clientX: sx, clientY: sy - 36,
                    }));

                    // 2) Touch-hold canceled when entering edit mode
                    core.setEdit(false);
                    const lamp2 = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r2 = lamp2.getBoundingClientRect();
                    lamp2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 61, pointerType: "touch",
                        clientX: r2.left + r2.width / 2, clientY: r2.top + r2.height / 2,
                    }));
                    const hadHold = Boolean(core.act && core.act.hold);
                    core.setEdit(true);
                    return {
                        editHint,
                        afterBrightEdit,
                        hadHold,
                        actAfterHoldEdit: core.act,
                    };
                }"""
            )
            self.assertTrue(res["afterBrightEdit"]["ringOnBefore"])
            self.assertIsNone(res["afterBrightEdit"]["act"])
            self.assertFalse(res["afterBrightEdit"]["ringOn"])
            self.assertIsNone(res["afterBrightEdit"]["ringPct"])
            self.assertEqual(res["afterBrightEdit"]["dragArcs"], 0)
            self.assertTrue(res["hadHold"])
            self.assertIsNone(res["actAfterHoldEdit"])

            page.wait_for_timeout(600)
            sheet_open = page.evaluate(
                '() => window.amap.core.el("#sheet").classList.contains("show")'
            )
            self.assertFalse(sheet_open)
            self.assertEqual(self.mock_ha_store.get_calls(), [])
        finally:
            context.close()

    def test_undo_mid_drag_reverts_active_drag_once_and_unpushed_act_pops_history(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    const editHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    // Commit a prior change so undoStack has 1 entry before starting a drag
                    const committedBefore = JSON.stringify(core.L);
                    core.pushUndo();
                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    light.x += 20;
                    core.paint();
                    const preDragLayout = JSON.stringify(core.L);

                    // 1) Active pushed vertex drag + undo() -> reverts only active drag, keeps prior entry
                    const vtx = core.svg.querySelector("rect.vtx");
                    const vr = vtx.getBoundingClientRect();
                    const vx = vr.left + vr.width / 2;
                    const vy = vr.top + vr.height / 2;
                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 70, pointerType: "touch",
                        clientX: vx, clientY: vy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 70, pointerType: "touch",
                        clientX: vx + 50, clientY: vy + 40,
                    }));
                    const vtxUndoLenDuring = core.undoStack.length;
                    const vtxMutatedDuring = JSON.stringify(core.L) !== preDragLayout;
                    core.undo();
                    const afterVtxUndo = {
                        act: core.act,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                        hint: core.el("#hint").textContent,
                        guides: core.gGuides.children.length,
                        saveCalls,
                    };
                    // Trailing move/up must be ignored
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 70, pointerType: "touch",
                        clientX: vx + 120, clientY: vy + 90,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 70, pointerType: "touch",
                        clientX: vx + 120, clientY: vy + 90,
                    }));
                    const afterVtxTrailing = {
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        saveCalls,
                    };

                    // 2) Active pushed lamp drag + Ctrl+Z -> reverts only active drag, keeps prior entry
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const lr = lamp.getBoundingClientRect();
                    const lx = lr.left + lr.width / 2;
                    const ly = lr.top + lr.height / 2;
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 71, pointerType: "touch",
                        clientX: lx, clientY: ly,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 71, pointerType: "touch",
                        clientX: lx + 60, clientY: ly + 50,
                    }));
                    document.dispatchEvent(new KeyboardEvent("keydown", {
                        key: "z", ctrlKey: true, bubbles: true, cancelable: true,
                    }));
                    const afterLampUndo = {
                        act: core.act,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };

                    // 3) Unpushed active pointerdown (this.act exists, pushed is falsy) + undo()
                    //    must clear this.act AND pop the prior committed undo entry.
                    const vtx2 = core.svg.querySelector("rect.vtx");
                    const vr2 = vtx2.getBoundingClientRect();
                    vtx2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 72, pointerType: "touch",
                        clientX: vr2.left + vr2.width / 2, clientY: vr2.top + vr2.height / 2,
                    }));
                    const unpushedActBefore = Boolean(core.act && !core.act.pushed);
                    core.undo();
                    const afterUnpushedUndo = {
                        unpushedActBefore,
                        act: core.act,
                        restoredToCommittedBefore: JSON.stringify(core.L) === committedBefore,
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                        saveCalls,
                    };

                    return {
                        editHint,
                        vtxUndoLenDuring,
                        vtxMutatedDuring,
                        afterVtxUndo,
                        afterVtxTrailing,
                        afterLampUndo,
                        afterUnpushedUndo,
                    };
                }"""
            )
            self.assertEqual(res["vtxUndoLenDuring"], 2)
            self.assertTrue(res["vtxMutatedDuring"])
            self.assertIsNone(res["afterVtxUndo"]["act"])
            self.assertTrue(res["afterVtxUndo"]["restoredToPreDrag"])
            self.assertEqual(res["afterVtxUndo"]["undoLen"], 1)
            self.assertFalse(res["afterVtxUndo"]["undoHidden"])
            self.assertEqual(res["afterVtxUndo"]["hint"], res["editHint"])
            self.assertEqual(res["afterVtxUndo"]["guides"], 0)
            self.assertEqual(res["afterVtxUndo"]["saveCalls"], 0)
            self.assertTrue(res["afterVtxTrailing"]["restoredToPreDrag"])
            self.assertEqual(res["afterVtxTrailing"]["saveCalls"], 0)

            self.assertIsNone(res["afterLampUndo"]["act"])
            self.assertTrue(res["afterLampUndo"]["restoredToPreDrag"])
            self.assertEqual(res["afterLampUndo"]["undoLen"], 1)
            self.assertEqual(res["afterLampUndo"]["saveCalls"], 0)

            self.assertTrue(res["afterUnpushedUndo"]["unpushedActBefore"])
            self.assertIsNone(res["afterUnpushedUndo"]["act"])
            self.assertTrue(res["afterUnpushedUndo"]["restoredToCommittedBefore"])
            self.assertEqual(res["afterUnpushedUndo"]["undoLen"], 0)
            self.assertTrue(res["afterUnpushedUndo"]["undoHidden"])
            self.assertEqual(res["afterUnpushedUndo"]["saveCalls"], 1)
        finally:
            context.close()

    def test_destroy_mid_drag_with_detached_dom_and_active_hold_timer(self):
        context, page = self._open_map_page()
        try:
            page_errors = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1) Destroy during a pushed vertex drag on a detached DOM
            res_drag = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const initialLayout = JSON.stringify(core.L);
                    const vtx = core.svg.querySelector("rect.vtx");
                    const vr = vtx.getBoundingClientRect();
                    const sx = vr.left + vr.width / 2;
                    const sy = vr.top + vr.height / 2;

                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 80, pointerType: "touch",
                        clientX: sx, clientY: sy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 80, pointerType: "touch",
                        clientX: sx + 50, clientY: sy + 40,
                    }));
                    const pushedDuring = Boolean(core.act && core.act.pushed);

                    // Detach DOM before destroy
                    if (core.wrap && core.wrap.parentNode) {
                        core.wrap.parentNode.removeChild(core.wrap);
                    }
                    core.destroy();

                    // Trailing pointer events after destroy must not throw or save
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 80, pointerType: "touch",
                        clientX: sx + 90, clientY: sy + 80,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 80, pointerType: "touch",
                        clientX: sx + 90, clientY: sy + 80,
                    }));

                    return {
                        pushedDuring,
                        destroyed: core._destroyed,
                        act: core.act,
                        layoutRestored: JSON.stringify(core.L) === initialLayout,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };
                }"""
            )
            self.assertTrue(res_drag["pushedDuring"])
            self.assertTrue(res_drag["destroyed"])
            self.assertIsNone(res_drag["act"])
            self.assertTrue(res_drag["layoutRestored"])
            self.assertEqual(res_drag["undoLen"], 0)
            self.assertEqual(res_drag["saveCalls"], 0)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

        # 2) Destroy during a live touch-hold with detached DOM cancels the 480ms timer
        context2, page2 = self._open_map_page()
        try:
            page_errors2 = []
            page2.on("pageerror", lambda err: page_errors2.append(str(err)))

            res_hold = page2.evaluate(
                """() => {
                    const core = window.amap.core;
                    let openSheetCalls = 0;
                    const origOpen = core.openLightSheet.bind(core);
                    core.openLightSheet = (e) => { openSheetCalls += 1; return origOpen(e); };
                    window.__openSheetCalls = () => openSheetCalls;

                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 81, pointerType: "touch",
                        clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
                    }));
                    const hadHold = Boolean(core.act && core.act.hold);

                    if (core.wrap && core.wrap.parentNode) {
                        core.wrap.parentNode.removeChild(core.wrap);
                    }
                    core.destroy();

                    return {
                        hadHold,
                        destroyed: core._destroyed,
                        act: core.act,
                    };
                }"""
            )
            self.assertTrue(res_hold["hadHold"])
            self.assertTrue(res_hold["destroyed"])
            self.assertIsNone(res_hold["act"])

            page2.wait_for_timeout(600)
            open_calls = page2.evaluate("() => window.__openSheetCalls()")
            self.assertEqual(open_calls, 0)
            self.assertEqual(page_errors2, [])
        finally:
            context2.close()

    def test_pointermove_and_finish_guards_when_edit_flag_cleared_directly(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    // 1) pointermove guard for vtx when EDIT becomes false
                    core.setEdit(true);
                    const initialLayout = JSON.stringify(core.L);
                    const vtx = core.svg.querySelector("rect.vtx");
                    const vr = vtx.getBoundingClientRect();
                    const vx = vr.left + vr.width / 2;
                    const vy = vr.top + vr.height / 2;
                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 90, pointerType: "touch",
                        clientX: vx, clientY: vy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 90, pointerType: "touch",
                        clientX: vx + 40, clientY: vy + 40,
                    }));
                    core.EDIT = false;
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 90, pointerType: "touch",
                        clientX: vx + 80, clientY: vy + 80,
                    }));
                    const afterMoveGuard = {
                        act: core.act,
                        layoutRestored: JSON.stringify(core.L) === initialLayout,
                        hint: core.el("#hint").textContent,
                        saveCalls,
                    };

                    // 2) finish guard for lamp move when EDIT becomes false before pointerup
                    core.setEdit(true);
                    const lamp = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                    const lr = lamp.getBoundingClientRect();
                    const lx = lr.left + lr.width / 2;
                    const ly = lr.top + lr.height / 2;
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0,
                        pointerId: 91, pointerType: "touch",
                        clientX: lx, clientY: ly,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true,
                        pointerId: 91, pointerType: "touch",
                        clientX: lx + 50, clientY: ly + 50,
                    }));
                    core.EDIT = false;
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true,
                        pointerId: 91, pointerType: "touch",
                        clientX: lx + 50, clientY: ly + 50,
                    }));
                    const afterFinishGuard = {
                        act: core.act,
                        hint: core.el("#hint").textContent,
                        saveCalls,
                    };

                    return { liveHint, afterMoveGuard, afterFinishGuard };
                }"""
            )
            self.assertIsNone(res["afterMoveGuard"]["act"])
            self.assertTrue(res["afterMoveGuard"]["layoutRestored"])
            self.assertEqual(res["afterMoveGuard"]["hint"], res["liveHint"])
            self.assertEqual(res["afterMoveGuard"]["saveCalls"], 0)

            self.assertIsNone(res["afterFinishGuard"]["act"])
            self.assertEqual(res["afterFinishGuard"]["hint"], res["liveHint"])
            self.assertEqual(res["afterFinishGuard"]["saveCalls"], 0)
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

        # Verify our new/modified pointer teardown, ring cleanup, undo, setEdit, and drag-cancel sections strictly use ES5
        pc_start = src.index("    var clearPress = function() {")
        pc_end = src.index('    svg.addEventListener("wheel",')
        ring_start = src.index("  clearRing() {")
        ring_end = src.index("  /* ---------- sheets ---------- */")
        undo_start = src.index("  undo() {")
        undo_end = src.index("  save() {")
        set_edit_start = src.index("  setEdit(on) {")
        set_edit_end = src.index("  async allOff(requireConfirm) {")
        destroy_start = src.index("  destroy() {")
        destroy_voice = src.index("    this.voiceDestroy();", destroy_start)
        vtx_guard_start = src.index('      if (a.kind === "vtx") {')
        vtx_guard_end = src.index('      if (a.mode === "move") {')

        for label, chunk in (
            ("pointerup/pointercancel handlers", src[pc_start:pc_end]),
            ("clearRing/cancelRing/endRing", src[ring_start:ring_end]),
            ("undo()", src[undo_start:undo_end]),
            ("setEdit()", src[set_edit_start:set_edit_end]),
            ("destroy() drag cancel", src[destroy_start:destroy_voice]),
            ("pointermove vtx guard", src[vtx_guard_start:vtx_guard_end]),
        ):
            self.assertIsNone(re.search(r"\b(let|const|async|await)\b", chunk), f"ES6 keyword found in {label}")
            self.assertNotIn("=>", chunk, f"Arrow function found in {label}")
            self.assertNotIn("`", chunk, f"Template literal found in {label}")
            self.assertNotIn("...", chunk, f"Spread/rest operator found in {label}")


if __name__ == "__main__":
    unittest.main()
