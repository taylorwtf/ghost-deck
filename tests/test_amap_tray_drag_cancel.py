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
    """Minimal in-process mock Home Assistant REST API for tray drag tests."""

    def __init__(self):
        self.states = [
            {
                "entity_id": "light.living_room_lr1",
                "state": "on",
                "attributes": {"friendly_name": "Living 1", "brightness": 180},
            },
            {
                "entity_id": "light.living_room_lr2",
                "state": "off",
                "attributes": {"friendly_name": "Living 2", "brightness": 0},
            },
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


class TestAmapTrayDragCancel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_tray_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_TRAY\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-tray"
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

    def _open_map_page(self, extra_query="", viewport=None, has_touch=False):
        vp = viewport or {"width": 1280, "height": 800}
        context = self.browser.new_context(viewport=vp, has_touch=has_touch)
        page = context.new_page()
        suffix = f"&{extra_query}" if extra_query else ""
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset{suffix}",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        return context, page

    @staticmethod
    def _cdp_touch_drag(cdp, points):
        first_x, first_y = points[0]
        cdp.send(
            "Input.dispatchTouchEvent",
            {
                "type": "touchStart",
                "touchPoints": [{"x": round(first_x), "y": round(first_y), "id": 1}],
            },
        )
        for x, y in points[1:]:
            cdp.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchMove",
                    "touchPoints": [{"x": round(x), "y": round(y), "id": 1}],
                },
            )
        cdp.send(
            "Input.dispatchTouchEvent",
            {
                "type": "touchEnd",
                "touchPoints": [],
            },
        )

    def test_pointercancel_before_exit_does_not_leak_listeners_to_live_mode(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveHint = core.el("#hint").textContent;
                    core.setEdit(true);

                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };
                    const item = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    const rect = core.svg.getBoundingClientRect();
                    const svgX = Math.round(rect.left + rect.width * 0.25);
                    const svgY = Math.round(rect.top + rect.height * 0.25);

                    item.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        pointerId: 1,
                        pointerType: "touch",
                    }));
                    const activeAfterDown = typeof core._cancelTrayDrag === "function";

                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true,
                        pointerId: 1,
                        pointerType: "touch",
                    }));
                    const activeAfterCancel = core._cancelTrayDrag !== null;

                    core.setEdit(false);

                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 1,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 1,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));

                    return {
                        before,
                        after: { x: light.x, y: light.y },
                        saveCalls,
                        activeAfterDown,
                        activeAfterCancel,
                        liveHint,
                        finalHint: core.el("#hint").textContent,
                    };
                }"""
            )
            self.assertTrue(res["activeAfterDown"])
            self.assertFalse(res["activeAfterCancel"])
            self.assertEqual(res["after"], res["before"])
            self.assertEqual(res["saveCalls"], 0)
            self.assertEqual(res["finalHint"], res["liveHint"])
        finally:
            context.close()

    def test_pointercancel_after_partial_move_skips_save_and_restores_edit_hint(self):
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
                    const readSvgPos = () => {
                        const ring = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"] circle.ring');
                        return ring ? { x: Number(ring.getAttribute("cx")), y: Number(ring.getAttribute("cy")) } : null;
                    };
                    const svgBefore = readSvgPos();
                    const undoLenBefore = core.undoStack.length;
                    const undoHiddenBefore = core.el("#bUndo").classList.contains("hide");

                    const item = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.25);
                    const y1 = Math.round(rect.top + rect.height * 0.25);
                    const x2 = Math.round(rect.left + rect.width * 0.70);
                    const y2 = Math.round(rect.top + rect.height * 0.70);

                    item.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                        clientX: x1,
                        clientY: y1,
                    }));
                    const afterPartialMove = { x: light.x, y: light.y };
                    const undoLenDuring = core.undoStack.length;
                    const undoHiddenDuring = core.el("#bUndo").classList.contains("hide");

                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                    }));
                    const hintAfterCancel = core.el("#hint").textContent;
                    const undoLenAfterCancel = core.undoStack.length;
                    const undoHiddenAfterCancel = core.el("#bUndo").classList.contains("hide");
                    const svgAfterCancel = readSvgPos();

                    // Subsequent move/up must be ignored after cancel
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                        clientX: x2,
                        clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                        clientX: x2,
                        clientY: y2,
                    }));

                    return {
                        editHint,
                        hintAfterCancel,
                        before,
                        svgBefore,
                        afterPartialMove,
                        afterPostCancel: { x: light.x, y: light.y },
                        svgAfterCancel,
                        undoLenBefore,
                        undoLenDuring,
                        undoLenAfterCancel,
                        undoHiddenBefore,
                        undoHiddenDuring,
                        undoHiddenAfterCancel,
                        saveCalls,
                        cancelRefCleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(res["saveCalls"], 0)
            self.assertEqual(res["hintAfterCancel"], res["editHint"])
            self.assertNotEqual(res["afterPartialMove"], res["before"])
            self.assertEqual(res["undoLenDuring"], res["undoLenBefore"] + 1)
            self.assertFalse(res["undoHiddenDuring"])
            self.assertEqual(res["afterPostCancel"], res["before"])
            self.assertEqual(res["svgAfterCancel"], res["svgBefore"])
            self.assertEqual(res["undoLenAfterCancel"], res["undoLenBefore"])
            self.assertEqual(res["undoHiddenAfterCancel"], res["undoHiddenBefore"])
            self.assertTrue(res["cancelRefCleared"])
        finally:
            context.close()

    def test_mismatched_pointer_id_events_are_ignored(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };
                    const item = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    const rect = core.svg.getBoundingClientRect();
                    const xOther = Math.round(rect.left + rect.width * 0.22);
                    const yOther = Math.round(rect.top + rect.height * 0.22);
                    const xOwner = Math.round(rect.left + rect.width * 0.35);
                    const yOwner = Math.round(rect.top + rect.height * 0.35);

                    item.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        pointerId: 10,
                        pointerType: "touch",
                    }));

                    // Events from a second finger (pointerId: 11) must not move or end the drag
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 11,
                        pointerType: "touch",
                        clientX: xOther,
                        clientY: yOther,
                    }));
                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true,
                        pointerId: 11,
                        pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 11,
                        pointerType: "touch",
                        clientX: xOther,
                        clientY: yOther,
                    }));

                    const afterOther = { x: light.x, y: light.y };
                    const stillActive = core._cancelTrayDrag !== null;
                    const saveCallsAfterOther = saveCalls;

                    // Now originating pointerId: 10 moves and releases
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 10,
                        pointerType: "touch",
                        clientX: xOwner,
                        clientY: yOwner,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 10,
                        pointerType: "touch",
                        clientX: xOwner,
                        clientY: yOwner,
                    }));

                    return {
                        before,
                        afterOther,
                        stillActive,
                        saveCallsAfterOther,
                        afterOwner: { x: light.x, y: light.y },
                        saveCallsFinal: saveCalls,
                        clearedAfterOwner: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(res["afterOther"], res["before"])
            self.assertTrue(res["stillActive"])
            self.assertEqual(res["saveCallsAfterOther"], 0)
            self.assertNotEqual(res["afterOwner"], res["before"])
            self.assertEqual(res["saveCallsFinal"], 1)
            self.assertTrue(res["clearedAfterOwner"])
        finally:
            context.close()

    def test_set_edit_false_and_destroy_teardown_active_drag(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const rect = core.svg.getBoundingClientRect();
                    const svgX = Math.round(rect.left + rect.width * 0.25);
                    const svgY = Math.round(rect.top + rect.height * 0.25);

                    // 1) Teardown via setEdit(false)
                    core.setEdit(true);
                    const beforeExit = { x: light.x, y: light.y };
                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 3, pointerType: "touch" })
                    );
                    core.setEdit(false);
                    const clearedOnExit = core._cancelTrayDrag === null;
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 3,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 3,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));
                    const afterExit = { x: light.x, y: light.y };
                    const hintAfterExit = core.el("#hint").textContent;

                    // 2) Teardown via destroy() mid-drag with detached DOM
                    core.setEdit(true);
                    const beforeDestroy = { x: light.x, y: light.y };
                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 4, pointerType: "touch" })
                    );
                    const hintNode = core.el("#hint");
                    hintNode.textContent = "SENTINEL_HINT";
                    if (hintNode.parentNode) hintNode.parentNode.removeChild(hintNode);
                    if (core.wrap.parentNode) core.wrap.parentNode.removeChild(core.wrap);

                    let destroyThrew = false;
                    try {
                        core.destroy();
                    } catch (err) {
                        destroyThrew = true;
                    }
                    const clearedOnDestroy = core._cancelTrayDrag === null;
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 4,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 4,
                        pointerType: "touch",
                        clientX: svgX,
                        clientY: svgY,
                    }));

                    return {
                        liveHint,
                        hintAfterExit,
                        beforeExit,
                        afterExit,
                        clearedOnExit,
                        beforeDestroy,
                        afterDestroy: { x: light.x, y: light.y },
                        destroyThrew,
                        clearedOnDestroy,
                        detachedHintText: hintNode.textContent,
                        saveCalls,
                    };
                }"""
            )
            self.assertTrue(res["clearedOnExit"])
            self.assertEqual(res["afterExit"], res["beforeExit"])
            self.assertEqual(res["hintAfterExit"], res["liveHint"])
            self.assertFalse(res["destroyThrew"])
            self.assertTrue(res["clearedOnDestroy"])
            self.assertEqual(res["afterDestroy"], res["beforeDestroy"])
            self.assertEqual(res["detachedHintText"], "SENTINEL_HINT")
            self.assertEqual(res["saveCalls"], 0)
        finally:
            context.close()

    def test_missing_data_light_and_overlapping_drags_handled_safely(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const rect = core.svg.getBoundingClientRect();
                    const svgX1 = Math.round(rect.left + rect.width * 0.25);
                    const svgY1 = Math.round(rect.top + rect.height * 0.25);
                    const svgX2 = Math.round(rect.left + rect.width * 0.40);
                    const svgY2 = Math.round(rect.top + rect.height * 0.40);

                    // 1) Missing data-light item must return early without throwing or attaching listeners
                    const bogus = document.createElement("div");
                    bogus.className = "item";
                    bogus.dataset.light = "light.does_not_exist";
                    core.el("#tray").appendChild(bogus);

                    let missingThrew = false;
                    try {
                        bogus.dispatchEvent(new PointerEvent("pointerdown", {
                            bubbles: true,
                            pointerId: 5,
                            pointerType: "touch",
                        }));
                        document.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true,
                            pointerId: 5,
                            pointerType: "touch",
                            clientX: svgX1,
                            clientY: svgY1,
                        }));
                        document.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true,
                            pointerId: 5,
                            pointerType: "touch",
                            clientX: svgX1,
                            clientY: svgY1,
                        }));
                    } catch (err) {
                        missingThrew = true;
                    }
                    const cancelRefAfterMissing = core._cancelTrayDrag;

                    // 2) Overlapping pointerdown cancels the first drag instead of stacking listeners
                    const l1 = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const l2 = core.L.lights.find((x) => x.e === "light.living_room_lr2");
                    const before1 = { x: l1.x, y: l1.y };
                    const before2 = { x: l2.x, y: l2.y };

                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 20, pointerType: "touch" })
                    );
                    core.el('#tray .item[data-light="light.living_room_lr2"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 21, pointerType: "touch" })
                    );

                    // First pointer moves/releases -> must do nothing because it was replaced
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 20,
                        pointerType: "touch",
                        clientX: svgX1,
                        clientY: svgY1,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 20,
                        pointerType: "touch",
                        clientX: svgX1,
                        clientY: svgY1,
                    }));

                    // Second pointer moves/releases -> must move l2 and save once
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 21,
                        pointerType: "touch",
                        clientX: svgX2,
                        clientY: svgY2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 21,
                        pointerType: "touch",
                        clientX: svgX2,
                        clientY: svgY2,
                    }));

                    return {
                        missingThrew,
                        cancelRefAfterMissingNull: cancelRefAfterMissing === null,
                        before1,
                        after1: { x: l1.x, y: l1.y },
                        before2,
                        after2: { x: l2.x, y: l2.y },
                        saveCalls,
                        clearedFinal: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertFalse(res["missingThrew"])
            self.assertTrue(res["cancelRefAfterMissingNull"])
            self.assertEqual(res["after1"], res["before1"])
            self.assertNotEqual(res["after2"], res["before2"])
            self.assertEqual(res["saveCalls"], 1)
            self.assertTrue(res["clearedFinal"])
        finally:
            context.close()

    def test_normal_edit_drag_persists_live_click_works_and_pan_y_preserved(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const trayTouchAction = getComputedStyle(core.el("#tray")).touchAction;

                    // Live-mode click on tray item still opens light sheet
                    const liveItem = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    liveItem.click();
                    const sheetOpenedLive = core.el("#sheet").classList.contains("show");

                    // Normal edit-mode drag persists
                    core.setEdit(true);
                    const editHint = core.el("#hint").textContent;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };
                    const editItem = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    const rect = core.svg.getBoundingClientRect();
                    const svgX = Math.round(rect.left + rect.width * 0.30);
                    const svgY = Math.round(rect.top + rect.height * 0.30);

                    editItem.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        pointerId: 7,
                        pointerType: "mouse",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 7,
                        pointerType: "mouse",
                        clientX: svgX,
                        clientY: svgY,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 7,
                        pointerType: "mouse",
                        clientX: svgX,
                        clientY: svgY,
                    }));

                    return {
                        trayTouchAction,
                        sheetOpenedLive,
                        before,
                        after: { x: light.x, y: light.y },
                        saveCalls,
                        editHint,
                        finalHint: core.el("#hint").textContent,
                        cleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(res["trayTouchAction"], "pan-y")
            self.assertTrue(res["sheetOpenedLive"])
            self.assertNotEqual(res["after"], res["before"])
            self.assertEqual(res["saveCalls"], 1)
            self.assertEqual(res["finalHint"], res["editHint"])
            self.assertTrue(res["cleared"])
        finally:
            context.close()

    def test_set_edit_false_after_partial_move_reverts_coordinates_undo_and_svg(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };
                    const readSvgPos = () => {
                        const ring = core.gLamps.querySelector('g.lamp[data-light="light.living_room_lr1"] circle.ring');
                        return ring ? { x: Number(ring.getAttribute("cx")), y: Number(ring.getAttribute("cy")) } : null;
                    };
                    const svgBefore = readSvgPos();
                    const undoLenBefore = core.undoStack.length;

                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.25);
                    const y1 = Math.round(rect.top + rect.height * 0.25);

                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 30, pointerType: "touch" })
                    );
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 30,
                        pointerType: "touch",
                        clientX: x1,
                        clientY: y1,
                    }));
                    const duringMove = { x: light.x, y: light.y };
                    const undoLenDuring = core.undoStack.length;

                    core.setEdit(false);

                    // Post-exit events must not move or save
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 30,
                        pointerType: "touch",
                        clientX: x1 + 40,
                        clientY: y1 + 40,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 30,
                        pointerType: "touch",
                        clientX: x1 + 40,
                        clientY: y1 + 40,
                    }));

                    return {
                        before,
                        svgBefore,
                        duringMove,
                        afterExit: { x: light.x, y: light.y },
                        svgAfterExit: readSvgPos(),
                        undoLenBefore,
                        undoLenDuring,
                        undoLenAfterExit: core.undoStack.length,
                        undoHiddenAfterExit: core.el("#bUndo").classList.contains("hide"),
                        saveCalls,
                        cleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertNotEqual(res["duringMove"], res["before"])
            self.assertEqual(res["undoLenDuring"], res["undoLenBefore"] + 1)
            self.assertEqual(res["afterExit"], res["before"])
            self.assertEqual(res["svgAfterExit"], res["svgBefore"])
            self.assertEqual(res["undoLenAfterExit"], res["undoLenBefore"])
            self.assertTrue(res["undoHiddenAfterExit"])
            self.assertEqual(res["saveCalls"], 0)
            self.assertTrue(res["cleared"])
        finally:
            context.close()

    def test_overlapping_pointerdown_after_partial_move_reverts_first_drag_and_preserves_undo_cap(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    // Pre-fill undoStack to its 30-entry cap to verify rollback preserves entry 0
                    for (let i = 0; i < 30; i += 1) {
                        core.undoStack.push(JSON.stringify({ sentinel: i }));
                    }
                    core.el("#bUndo").classList.remove("hide");
                    const firstEntryBefore = core.undoStack[0];

                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const l1 = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const l2 = core.L.lights.find((x) => x.e === "light.living_room_lr2");
                    const before1 = { x: l1.x, y: l1.y };
                    const before2 = { x: l2.x, y: l2.y };
                    const readSvgPos = (entityId) => {
                        const ring = core.gLamps.querySelector(`g.lamp[data-light="${entityId}"] circle.ring`);
                        return ring ? { x: Number(ring.getAttribute("cx")), y: Number(ring.getAttribute("cy")) } : null;
                    };
                    const svgBefore1 = readSvgPos("light.living_room_lr1");

                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.25);
                    const y1 = Math.round(rect.top + rect.height * 0.25);
                    const x2 = Math.round(rect.left + rect.width * 0.42);
                    const y2 = Math.round(rect.top + rect.height * 0.42);

                    // First drag starts and partially moves l1
                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 40, pointerType: "touch" })
                    );
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 40,
                        pointerType: "touch",
                        clientX: x1,
                        clientY: y1,
                    }));
                    const moved1 = { x: l1.x, y: l1.y };

                    // Overlapping pointerdown on l2 must roll back l1 and restore the 30-entry stack
                    core.el('#tray .item[data-light="light.living_room_lr2"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 41, pointerType: "touch" })
                    );
                    const afterOverlap1 = { x: l1.x, y: l1.y };
                    const svgAfterOverlap1 = readSvgPos("light.living_room_lr1");
                    const undoLenAfterOverlap = core.undoStack.length;
                    const firstEntryAfterOverlap = core.undoStack[0];
                    const undoHiddenAfterOverlap = core.el("#bUndo").classList.contains("hide");

                    // Second drag commits l2
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 41,
                        pointerType: "touch",
                        clientX: x2,
                        clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        pointerId: 41,
                        pointerType: "touch",
                        clientX: x2,
                        clientY: y2,
                    }));

                    return {
                        before1,
                        svgBefore1,
                        moved1,
                        afterOverlap1,
                        svgAfterOverlap1,
                        firstEntryBefore,
                        firstEntryAfterOverlap,
                        undoLenAfterOverlap,
                        undoHiddenAfterOverlap,
                        before2,
                        after2: { x: l2.x, y: l2.y },
                        saveCalls,
                    };
                }"""
            )
            self.assertNotEqual(res["moved1"], res["before1"])
            self.assertEqual(res["afterOverlap1"], res["before1"])
            self.assertEqual(res["svgAfterOverlap1"], res["svgBefore1"])
            self.assertEqual(res["undoLenAfterOverlap"], 30)
            self.assertEqual(res["firstEntryAfterOverlap"], res["firstEntryBefore"])
            self.assertFalse(res["undoHiddenAfterOverlap"])
            self.assertNotEqual(res["after2"], res["before2"])
            self.assertEqual(res["saveCalls"], 1)
        finally:
            context.close()

    def test_destroy_after_partial_move_reverts_in_memory_without_touching_detached_dom(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const before = { x: light.x, y: light.y };
                    const undoLenBefore = core.undoStack.length;
                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.25);
                    const y1 = Math.round(rect.top + rect.height * 0.25);

                    core.el('#tray .item[data-light="light.living_room_lr1"]').dispatchEvent(
                        new PointerEvent("pointerdown", { bubbles: true, pointerId: 50, pointerType: "touch" })
                    );
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        pointerId: 50,
                        pointerType: "touch",
                        clientX: x1,
                        clientY: y1,
                    }));
                    const moved = { x: light.x, y: light.y };

                    const hintNode = core.el("#hint");
                    const undoBtn = core.el("#bUndo");
                    hintNode.textContent = "DETACHED_HINT_SENTINEL";
                    undoBtn.classList.remove("hide");
                    if (hintNode.parentNode) hintNode.parentNode.removeChild(hintNode);
                    if (undoBtn.parentNode) undoBtn.parentNode.removeChild(undoBtn);
                    if (core.wrap.parentNode) core.wrap.parentNode.removeChild(core.wrap);

                    let destroyThrew = false;
                    try {
                        core.destroy();
                    } catch (err) {
                        destroyThrew = true;
                    }

                    return {
                        before,
                        moved,
                        afterDestroy: { x: light.x, y: light.y },
                        undoLenBefore,
                        undoLenAfterDestroy: core.undoStack.length,
                        destroyThrew,
                        detachedHintText: hintNode.textContent,
                        detachedUndoHidden: undoBtn.classList.contains("hide"),
                    };
                }"""
            )
            self.assertNotEqual(res["moved"], res["before"])
            self.assertFalse(res["destroyThrew"])
            self.assertEqual(res["afterDestroy"], res["before"])
            self.assertEqual(res["undoLenAfterDestroy"], res["undoLenBefore"])
            self.assertEqual(res["detachedHintText"], "DETACHED_HINT_SENTINEL")
            self.assertFalse(res["detachedUndoHidden"])
        finally:
            context.close()

    def test_undo_guarded_in_live_and_kiosk_modes_but_works_in_edit_mode(self):
        # 1) Live mode vs Edit mode
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const origPos = { x: light.x, y: light.y };

                    // Create an undoable edit in edit mode, then return to live mode
                    core.setEdit(true);
                    core.pushUndo();
                    light.x = origPos.x + 50;
                    light.y = origPos.y + 50;
                    const editedPos = { x: light.x, y: light.y };
                    core.setEdit(false);

                    const dispatchUndoKey = (opts) => {
                        const ev = new KeyboardEvent("keydown", Object.assign({
                            key: "z",
                            bubbles: true,
                            cancelable: true,
                        }, opts));
                        document.dispatchEvent(ev);
                        return ev.defaultPrevented;
                    };

                    // Live mode: Ctrl+Z, Cmd+Z, and direct core.undo() must be no-ops
                    const liveCtrlPrevented = dispatchUndoKey({ ctrlKey: true });
                    const liveCmdPrevented = dispatchUndoKey({ metaKey: true });
                    core.undo();
                    const afterLiveUndoPos = {
                        x: core.L.lights.find((x) => x.e === "light.living_room_lr1").x,
                        y: core.L.lights.find((x) => x.e === "light.living_room_lr1").y,
                    };
                    const liveUndoLen = core.undoStack.length;
                    const liveSaveCalls = saveCalls;

                    // Re-enter edit mode: Ctrl+Z must undo
                    core.setEdit(true);
                    const editCtrlPrevented = dispatchUndoKey({ ctrlKey: true });
                    const afterEditCtrlPos = {
                        x: core.L.lights.find((x) => x.e === "light.living_room_lr1").x,
                        y: core.L.lights.find((x) => x.e === "light.living_room_lr1").y,
                    };
                    const editCtrlUndoLen = core.undoStack.length;
                    const editCtrlSaveCalls = saveCalls;

                    // Cmd+Z in edit mode must also undo
                    core.pushUndo();
                    const l2 = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    l2.x = origPos.x + 80;
                    const editCmdPrevented = dispatchUndoKey({ metaKey: true });
                    const afterEditCmdPos = {
                        x: core.L.lights.find((x) => x.e === "light.living_room_lr1").x,
                        y: core.L.lights.find((x) => x.e === "light.living_room_lr1").y,
                    };
                    const editCmdSaveCalls = saveCalls;

                    return {
                        origPos,
                        editedPos,
                        liveCtrlPrevented,
                        liveCmdPrevented,
                        afterLiveUndoPos,
                        liveUndoLen,
                        liveSaveCalls,
                        editCtrlPrevented,
                        afterEditCtrlPos,
                        editCtrlUndoLen,
                        editCtrlSaveCalls,
                        editCmdPrevented,
                        afterEditCmdPos,
                        editCmdSaveCalls,
                    };
                }"""
            )
            self.assertFalse(res["liveCtrlPrevented"])
            self.assertFalse(res["liveCmdPrevented"])
            self.assertEqual(res["afterLiveUndoPos"], res["editedPos"])
            self.assertEqual(res["liveUndoLen"], 1)
            self.assertEqual(res["liveSaveCalls"], 0)
            self.assertTrue(res["editCtrlPrevented"])
            self.assertEqual(res["afterEditCtrlPos"], res["origPos"])
            self.assertEqual(res["editCtrlUndoLen"], 0)
            self.assertEqual(res["editCtrlSaveCalls"], 1)
            self.assertTrue(res["editCmdPrevented"])
            self.assertEqual(res["afterEditCmdPos"], res["origPos"])
            self.assertEqual(res["editCmdSaveCalls"], 2)
        finally:
            context.close()

        # 2) Kiosk mode: Ctrl+Z, Cmd+Z, and direct core.undo() must be no-ops
        kiosk_ctx, kiosk_page = self._open_map_page(extra_query="kiosk=1")
        try:
            kiosk_res = kiosk_page.evaluate(
                """() => {
                    const core = window.amap.core;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = () => { saveCalls += 1; return origSave(); };

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const origPos = { x: light.x, y: light.y };
                    const mutatedSnapshot = JSON.parse(JSON.stringify(core.L));
                    mutatedSnapshot.lights.find((x) => x.e === "light.living_room_lr1").x = origPos.x + 100;
                    core.undoStack.push(JSON.stringify(mutatedSnapshot));

                    const dispatchUndoKey = (opts) => {
                        const ev = new KeyboardEvent("keydown", Object.assign({
                            key: "z",
                            bubbles: true,
                            cancelable: true,
                        }, opts));
                        document.dispatchEvent(ev);
                        return ev.defaultPrevented;
                    };

                    const ctrlPrevented = dispatchUndoKey({ ctrlKey: true });
                    const cmdPrevented = dispatchUndoKey({ metaKey: true });
                    core.undo();

                    // Even if EDIT were flipped true in kiosk mode, kiosk guard must still block undo
                    core.EDIT = true;
                    const forcedEditCtrlPrevented = dispatchUndoKey({ ctrlKey: true });
                    core.undo();

                    return {
                        isKiosk: core.kiosk,
                        origPos,
                        afterPos: {
                            x: core.L.lights.find((x) => x.e === "light.living_room_lr1").x,
                            y: core.L.lights.find((x) => x.e === "light.living_room_lr1").y,
                        },
                        undoLen: core.undoStack.length,
                        saveCalls,
                        ctrlPrevented,
                        cmdPrevented,
                        forcedEditCtrlPrevented,
                    };
                }"""
            )
            self.assertTrue(kiosk_res["isKiosk"])
            self.assertEqual(kiosk_res["afterPos"], kiosk_res["origPos"])
            self.assertEqual(kiosk_res["undoLen"], 1)
            self.assertEqual(kiosk_res["saveCalls"], 0)
            self.assertFalse(kiosk_res["ctrlPrevented"])
            self.assertFalse(kiosk_res["cmdPrevented"])
            self.assertFalse(kiosk_res["forcedEditCtrlPrevented"])
        finally:
            kiosk_ctx.close()

    def test_undo_mid_tray_drag_reverts_pushed_drag_once_and_unpushed_pops_history(self):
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

                    const toasts = [];
                    const origToast = core.toast.bind(core);
                    core.toast = (msg, err) => {
                        toasts.push(String(msg));
                        return origToast(msg, err);
                    };

                    const readLamp = () => {
                        const l = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                        return { x: l.x, y: l.y };
                    };
                    const readSvgPos = () => {
                        const g = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                        const c = g ? g.querySelector("circle.lamp-ring") : null;
                        return c ? { cx: Number(c.getAttribute("cx")), cy: Number(c.getAttribute("cy")) } : null;
                    };
                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.25);
                    const y1 = Math.round(rect.top + rect.height * 0.25);
                    const x2 = Math.round(rect.left + rect.width * 0.72);
                    const y2 = Math.round(rect.top + rect.height * 0.72);

                    // Commit a prior change so undoStack has 1 entry before starting a tray drag
                    const committedBefore = JSON.stringify(core.L);
                    core.pushUndo();
                    const light0 = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    light0.x += 20;
                    core.paint();
                    const preDragLayout = JSON.stringify(core.L);
                    const preDragPos = readLamp();
                    const preDragSvg = readSvgPos();

                    // 1) Active pushed tray drag + core.undo() -> reverts only active drag, keeps prior entry
                    const item1 = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    item1.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 80, pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 80, pointerType: "touch",
                        clientX: x1, clientY: y1,
                    }));
                    const duringCoreUndo = {
                        undoLen: core.undoStack.length,
                        mutated: JSON.stringify(core.L) !== preDragLayout,
                        hasCancelHook: typeof core._cancelTrayDrag === "function",
                    };
                    core.undo();
                    const afterCoreUndo = {
                        cancelHookCleared: core._cancelTrayDrag === null,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        pos: readLamp(),
                        svg: readSvgPos(),
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                        hint: core.el("#hint").textContent,
                        saveCalls,
                    };
                    // Trailing pointermove, pointerup, pointercancel must be ignored
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 80, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 80, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true, pointerId: 80, pointerType: "touch",
                    }));
                    const afterCoreUndoTrailing = {
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        undoLen: core.undoStack.length,
                        saveCalls,
                        hint: core.el("#hint").textContent,
                    };

                    // 2) Active pushed tray drag + Ctrl+Z and Cmd+Z -> reverts only active drag once
                    const item2 = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    item2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 81, pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 81, pointerType: "touch",
                        clientX: x1, clientY: y1,
                    }));
                    document.dispatchEvent(new KeyboardEvent("keydown", {
                        key: "z", ctrlKey: true, bubbles: true, cancelable: true,
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 81, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 81, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    const afterCtrlZ = {
                        cancelHookCleared: core._cancelTrayDrag === null,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };

                    item2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 82, pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 82, pointerType: "touch",
                        clientX: x1, clientY: y1,
                    }));
                    document.dispatchEvent(new KeyboardEvent("keydown", {
                        key: "z", metaKey: true, bubbles: true, cancelable: true,
                    }));
                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true, pointerId: 82, pointerType: "touch",
                    }));
                    const afterCmdZ = {
                        cancelHookCleared: core._cancelTrayDrag === null,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };

                    // 3) Unpushed tray drag (pointerdown only, never crossed #svg) + core.undo()
                    //    must detach listeners AND pop the prior committed undo entry.
                    const item3 = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    item3.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 83, pointerType: "touch",
                    }));
                    const unpushedHookBefore = typeof core._cancelTrayDrag === "function";
                    core.undo();
                    const afterUnpushedUndo = {
                        unpushedHookBefore,
                        cancelHookCleared: core._cancelTrayDrag === null,
                        restoredToCommittedBefore: JSON.stringify(core.L) === committedBefore,
                        undoLen: core.undoStack.length,
                        undoHidden: core.el("#bUndo").classList.contains("hide"),
                        saveCalls,
                    };
                    // Trailing pointermove over #svg, pointerup, pointercancel must be ignored
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 83, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 83, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, cancelable: true, pointerId: 83, pointerType: "touch",
                    }));
                    const afterUnpushedTrailing = {
                        restoredToCommittedBefore: JSON.stringify(core.L) === committedBefore,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };

                    // 4) Unpushed tray drag with empty undoStack + core.undo()
                    //    must still clear _cancelTrayDrag and show "nothing to undo" toast.
                    const item4 = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    item4.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 84, pointerType: "touch",
                    }));
                    const emptyHookBefore = typeof core._cancelTrayDrag === "function";
                    toasts.length = 0;
                    core.undo();
                    const afterEmptyUnpushedUndo = {
                        emptyHookBefore,
                        cancelHookCleared: core._cancelTrayDrag === null,
                        toasts: toasts.slice(),
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 84, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    document.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 84, pointerType: "touch",
                        clientX: x2, clientY: y2,
                    }));
                    const afterEmptyTrailing = {
                        restoredToCommittedBefore: JSON.stringify(core.L) === committedBefore,
                        undoLen: core.undoStack.length,
                        saveCalls,
                    };

                    return {
                        editHint,
                        preDragPos,
                        preDragSvg,
                        duringCoreUndo,
                        afterCoreUndo,
                        afterCoreUndoTrailing,
                        afterCtrlZ,
                        afterCmdZ,
                        afterUnpushedUndo,
                        afterUnpushedTrailing,
                        afterEmptyUnpushedUndo,
                        afterEmptyTrailing,
                    };
                }"""
            )
            self.assertEqual(res["duringCoreUndo"]["undoLen"], 2)
            self.assertTrue(res["duringCoreUndo"]["mutated"])
            self.assertTrue(res["duringCoreUndo"]["hasCancelHook"])

            self.assertTrue(res["afterCoreUndo"]["cancelHookCleared"])
            self.assertTrue(res["afterCoreUndo"]["restoredToPreDrag"])
            self.assertEqual(res["afterCoreUndo"]["pos"], res["preDragPos"])
            self.assertEqual(res["afterCoreUndo"]["svg"], res["preDragSvg"])
            self.assertEqual(res["afterCoreUndo"]["undoLen"], 1)
            self.assertFalse(res["afterCoreUndo"]["undoHidden"])
            self.assertEqual(res["afterCoreUndo"]["hint"], res["editHint"])
            self.assertEqual(res["afterCoreUndo"]["saveCalls"], 0)

            self.assertTrue(res["afterCoreUndoTrailing"]["restoredToPreDrag"])
            self.assertEqual(res["afterCoreUndoTrailing"]["undoLen"], 1)
            self.assertEqual(res["afterCoreUndoTrailing"]["saveCalls"], 0)
            self.assertEqual(res["afterCoreUndoTrailing"]["hint"], res["editHint"])

            self.assertTrue(res["afterCtrlZ"]["cancelHookCleared"])
            self.assertTrue(res["afterCtrlZ"]["restoredToPreDrag"])
            self.assertEqual(res["afterCtrlZ"]["undoLen"], 1)
            self.assertEqual(res["afterCtrlZ"]["saveCalls"], 0)

            self.assertTrue(res["afterCmdZ"]["cancelHookCleared"])
            self.assertTrue(res["afterCmdZ"]["restoredToPreDrag"])
            self.assertEqual(res["afterCmdZ"]["undoLen"], 1)
            self.assertEqual(res["afterCmdZ"]["saveCalls"], 0)

            self.assertTrue(res["afterUnpushedUndo"]["unpushedHookBefore"])
            self.assertTrue(res["afterUnpushedUndo"]["cancelHookCleared"])
            self.assertTrue(res["afterUnpushedUndo"]["restoredToCommittedBefore"])
            self.assertEqual(res["afterUnpushedUndo"]["undoLen"], 0)
            self.assertTrue(res["afterUnpushedUndo"]["undoHidden"])
            self.assertEqual(res["afterUnpushedUndo"]["saveCalls"], 1)

            self.assertTrue(res["afterUnpushedTrailing"]["restoredToCommittedBefore"])
            self.assertEqual(res["afterUnpushedTrailing"]["undoLen"], 0)
            self.assertEqual(res["afterUnpushedTrailing"]["saveCalls"], 1)

            self.assertTrue(res["afterEmptyUnpushedUndo"]["emptyHookBefore"])
            self.assertTrue(res["afterEmptyUnpushedUndo"]["cancelHookCleared"])
            self.assertIn("nothing to undo", res["afterEmptyUnpushedUndo"]["toasts"])
            self.assertEqual(res["afterEmptyUnpushedUndo"]["undoLen"], 0)
            self.assertEqual(res["afterEmptyUnpushedUndo"]["saveCalls"], 1)

            self.assertTrue(res["afterEmptyTrailing"]["restoredToCommittedBefore"])
            self.assertEqual(res["afterEmptyTrailing"]["undoLen"], 0)
            self.assertEqual(res["afterEmptyTrailing"]["saveCalls"], 1)
        finally:
            context.close()

    def test_undo_mid_tray_drag_at_30_entry_cap_preserves_oldest_history_entry(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);

                    // Fill undoStack to the 30-entry cap with distinct sentinel snapshots
                    core.undoStack = [];
                    for (let i = 0; i < 30; i += 1) {
                        const snap = JSON.parse(JSON.stringify(core.L));
                        snap.lights[0].x = 100 + i;
                        core.undoStack.push(JSON.stringify(snap));
                    }
                    const oldestBefore = core.undoStack[0];
                    const preDragLayout = JSON.stringify(core.L);

                    const rect = core.svg.getBoundingClientRect();
                    const x1 = Math.round(rect.left + rect.width * 0.30);
                    const y1 = Math.round(rect.top + rect.height * 0.30);

                    const item = core.el('#tray .item[data-light="light.living_room_lr1"]');
                    item.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, pointerId: 90, pointerType: "touch",
                    }));
                    document.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 90, pointerType: "touch",
                        clientX: x1, clientY: y1,
                    }));
                    const oldestShiftedDuring = core.undoStack[0] !== oldestBefore;
                    core.undo();

                    return {
                        oldestShiftedDuring,
                        undoLenAfter: core.undoStack.length,
                        oldestPreserved: core.undoStack[0] === oldestBefore,
                        restoredToPreDrag: JSON.stringify(core.L) === preDragLayout,
                        cancelHookCleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertTrue(res["oldestShiftedDuring"])
            self.assertEqual(res["undoLenAfter"], 30)
            self.assertTrue(res["oldestPreserved"])
            self.assertTrue(res["restoredToPreDrag"])
            self.assertTrue(res["cancelHookCleared"])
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

    def test_edit_tray_drag_grip_structure_and_chrome56_css(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

        grip_rule = re.search(r"\.amap \.item \.drag-grip\{(?:\$\{[^}]+\}|[^}])*\}", src)
        self.assertIsNotNone(grip_rule, "Expected .amap .item .drag-grip CSS rule")
        rule_text = grip_rule.group(0)
        self.assertIn("touch-action:none", rule_text)
        self.assertIn("cursor:grab", rule_text)
        self.assertIn("flex:0 0 auto", rule_text)
        self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", rule_text), f"Chrome 56 guard: found gap in {rule_text}")
        self.assertIsNone(re.search(r"\bgrid\b", rule_text), f"Chrome 56 guard: found grid in {rule_text}")
        self.assertIsNone(re.search(r"\binset\s*:", rule_text), f"Chrome 56 guard: found inset in {rule_text}")

        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const liveGripCount = core.el("#tray").querySelectorAll(".drag-grip").length;
                    core.setEdit(true);
                    const tray = core.el("#tray");
                    const trayTouchAction = getComputedStyle(tray).touchAction;
                    const headings = Array.prototype.slice.call(tray.querySelectorAll("h2")).map((h) => h.textContent);
                    const rows = Array.prototype.slice.call(tray.querySelectorAll(".item[data-light]"));
                    const grips = rows.map((row) => {
                        const g = row.querySelector(".drag-grip");
                        if (!g) return null;
                        const cs = getComputedStyle(g);
                        const r = g.getBoundingClientRect();
                        return {
                            tag: g.tagName,
                            touchAction: cs.touchAction,
                            cursor: cs.cursor,
                            width: r.width,
                            height: r.height,
                            title: g.title,
                            ariaLabel: g.getAttribute("aria-label"),
                            text: g.textContent,
                        };
                    });
                    return {
                        liveGripCount,
                        trayTouchAction,
                        headings,
                        rowCount: rows.length,
                        grips,
                    };
                }"""
            )
            self.assertEqual(res["liveGripCount"], 0)
            self.assertEqual(res["trayTouchAction"], "pan-y")
            self.assertTrue(any("grip" in h.lower() for h in res["headings"]), res["headings"])
            self.assertGreater(res["rowCount"], 0)
            for g in res["grips"]:
                self.assertIsNotNone(g)
                self.assertEqual(g["tag"], "SPAN")
                self.assertEqual(g["touchAction"], "none")
                self.assertEqual(g["cursor"], "grab")
                self.assertGreaterEqual(g["width"], 44)
                self.assertGreaterEqual(g["height"], 44)
                self.assertTrue(g["title"])
                self.assertTrue(g["ariaLabel"])
                self.assertTrue(g["text"])
        finally:
            context.close()

    def test_cdp_touch_vertical_drag_on_grip_at_412x915_moves_lamp_without_pointercancel(self):
        context, page = self._open_map_page(viewport={"width": 412, "height": 915}, has_touch=True)
        try:
            cdp = context.new_cdp_session(page)
            setup = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    window.__dragTest = { cancelCount: 0, saveCalls: 0 };
                    document.addEventListener("pointercancel", () => { window.__dragTest.cancelCount += 1; });
                    const origSave = core.save.bind(core);
                    core.save = () => { window.__dragTest.saveCalls += 1; return origSave(); };

                    const tray = core.el("#tray");
                    const item = tray.querySelector('.item[data-light="light.living_room_lr1"]');
                    item.scrollIntoView({ block: "center" });

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const gripRect = item.querySelector(".drag-grip").getBoundingClientRect();
                    const svgRect = core.svg.getBoundingClientRect();
                    return {
                        before: { x: light.x, y: light.y },
                        trayScrollable: tray.scrollHeight > tray.clientHeight,
                        gripCenter: { x: gripRect.left + gripRect.width / 2, y: gripRect.top + gripRect.height / 2 },
                        target: { x: gripRect.left + gripRect.width / 2, y: svgRect.top + svgRect.height * 0.45 },
                    };
                }"""
            )
            self.assertTrue(setup["trayScrollable"])
            sx, sy = setup["gripCenter"]["x"], setup["gripCenter"]["y"]
            tx, ty = setup["target"]["x"], setup["target"]["y"]
            steps = 16
            points = [(sx + (tx - sx) * i / steps, sy + (ty - sy) * i / steps) for i in range(steps + 1)]
            self._cdp_touch_drag(cdp, points)
            page.wait_for_timeout(100)

            after = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return {
                        after: { x: light.x, y: light.y },
                        cancelCount: window.__dragTest.cancelCount,
                        saveCalls: window.__dragTest.saveCalls,
                        cleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(after["cancelCount"], 0)
            self.assertNotEqual(after["after"], setup["before"])
            self.assertEqual(after["saveCalls"], 1)
            self.assertTrue(after["cleared"])
        finally:
            context.close()

    def test_cdp_touch_steep_diagonal_drag_on_grip_at_1280x800_moves_lamp_without_pointercancel(self):
        context, page = self._open_map_page(viewport={"width": 1280, "height": 800}, has_touch=True)
        try:
            cdp = context.new_cdp_session(page)
            setup = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    window.__dragTest = { cancelCount: 0, saveCalls: 0 };
                    document.addEventListener("pointercancel", () => { window.__dragTest.cancelCount += 1; });
                    const origSave = core.save.bind(core);
                    core.save = () => { window.__dragTest.saveCalls += 1; return origSave(); };

                    const tray = core.el("#tray");
                    const item = tray.querySelector('.item[data-light="light.living_room_lr1"]');
                    item.scrollIntoView({ block: "end" });

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const gripRect = item.querySelector(".drag-grip").getBoundingClientRect();
                    const svgRect = core.svg.getBoundingClientRect();
                    return {
                        before: { x: light.x, y: light.y },
                        trayScrollable: tray.scrollHeight > tray.clientHeight,
                        gripCenter: { x: gripRect.left + gripRect.width / 2, y: gripRect.top + gripRect.height / 2 },
                        mid: { x: gripRect.left + gripRect.width / 2 - 40, y: Math.max(80, gripRect.top - 180) },
                        target: { x: svgRect.left + svgRect.width * 0.35, y: svgRect.top + svgRect.height * 0.25 },
                    };
                }"""
            )
            self.assertTrue(setup["trayScrollable"])
            sx, sy = setup["gripCenter"]["x"], setup["gripCenter"]["y"]
            mx, my = setup["mid"]["x"], setup["mid"]["y"]
            tx, ty = setup["target"]["x"], setup["target"]["y"]
            # Steep upward-left initial segment (|dy| >> |dx|) followed by diagonal into #svg
            points = [(sx + (mx - sx) * i / 8, sy + (my - sy) * i / 8) for i in range(9)]
            points.extend([(mx + (tx - mx) * i / 8, my + (ty - my) * i / 8) for i in range(1, 9)])
            self._cdp_touch_drag(cdp, points)
            page.wait_for_timeout(100)

            after = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return {
                        after: { x: light.x, y: light.y },
                        cancelCount: window.__dragTest.cancelCount,
                        saveCalls: window.__dragTest.saveCalls,
                        cleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(after["cancelCount"], 0)
            self.assertNotEqual(after["after"], setup["before"])
            self.assertEqual(after["saveCalls"], 1)
            self.assertTrue(after["cleared"])
        finally:
            context.close()

    def test_cdp_touch_vertical_swipe_on_label_scrolls_tray_without_moving_lamp(self):
        context, page = self._open_map_page(viewport={"width": 412, "height": 915}, has_touch=True)
        try:
            cdp = context.new_cdp_session(page)
            setup = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.setEdit(true);
                    window.__swipeTest = { saveCalls: 0 };
                    const origSave = core.save.bind(core);
                    core.save = () => { window.__swipeTest.saveCalls += 1; return origSave(); };

                    const tray = core.el("#tray");
                    const item = tray.querySelector('.item[data-light="light.living_room_lr1"]');
                    item.scrollIntoView({ block: "center" });

                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    const nmRect = item.querySelector(".nm").getBoundingClientRect();
                    const trayRect = tray.getBoundingClientRect();
                    return {
                        before: { x: light.x, y: light.y },
                        undoBefore: core.undoStack.length,
                        scrollBefore: tray.scrollTop,
                        trayScrollable: tray.scrollHeight > tray.clientHeight,
                        startX: nmRect.left + nmRect.width / 2,
                        startY: nmRect.top + nmRect.height / 2,
                        endY: Math.min(trayRect.bottom - 12, nmRect.top + nmRect.height / 2 + 120),
                    };
                }"""
            )
            self.assertTrue(setup["trayScrollable"])
            self.assertGreater(setup["scrollBefore"], 0)
            sx, sy, ey = setup["startX"], setup["startY"], setup["endY"]
            steps = 12
            points = [(sx, sy + (ey - sy) * i / steps) for i in range(steps + 1)]
            self._cdp_touch_drag(cdp, points)
            page.wait_for_timeout(150)

            after = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const tray = core.el("#tray");
                    const light = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return {
                        after: { x: light.x, y: light.y },
                        undoAfter: core.undoStack.length,
                        scrollAfter: tray.scrollTop,
                        saveCalls: window.__swipeTest.saveCalls,
                        cleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertLess(after["scrollAfter"], setup["scrollBefore"])
            self.assertEqual(after["after"], setup["before"])
            self.assertEqual(after["undoAfter"], setup["undoBefore"])
            self.assertEqual(after["saveCalls"], 0)
            self.assertTrue(after["cleared"])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
