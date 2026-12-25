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

    def _open_map_page(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        return context, page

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

                    document.dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true,
                        pointerId: 2,
                        pointerType: "touch",
                    }));
                    const hintAfterCancel = core.el("#hint").textContent;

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
                        afterPartialMove,
                        afterPostCancel: { x: light.x, y: light.y },
                        saveCalls,
                        cancelRefCleared: core._cancelTrayDrag === null,
                    };
                }"""
            )
            self.assertEqual(res["saveCalls"], 0)
            self.assertEqual(res["hintAfterCancel"], res["editHint"])
            self.assertEqual(res["afterPostCancel"], res["afterPartialMove"])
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
