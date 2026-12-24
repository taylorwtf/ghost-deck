import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
TESTS_DIR = os.path.join(REPO_ROOT, "tests")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")
for p in (DECK_DIR, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deck_server
from test_amap_room_and_all_off import MockHAStateServer


class TestAmapVertexDragUnit(unittest.TestCase):
    def test_ref_limits_drag_vertex_and_polygon_validation_unit(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const defStart = src.indexOf("const DEFAULT =");
const icoStart = src.indexOf("const ico =");
const polyStart = src.indexOf("function polySignedArea(");
const mapCoreStart = src.indexOf("class MapCore {");
const restStart = src.indexOf("class RestBridge {");
assert.ok(defStart > 0 && icoStart > defStart && polyStart > icoStart && mapCoreStart > polyStart && restStart > mapCoreStart);

const snippet = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  "var P = { ui: '#fff', lamp: '#ff0' };",
  "var HINT_EDIT = 'edit';",
  "var HINT_LIVE = 'live';",
  "var SVGNS = 'http://www.w3.org/2000/svg';",
  src.slice(defStart, icoStart),
  src.slice(polyStart, restStart),
  "module.exports = { DEFAULT, MapCore, polySignedArea, isSimplePolygon, isValidCandidatePolygon };"
].join("\n");

const sandbox = {
  module: { exports: null },
  Math,
  JSON,
  Set,
  Map,
  Array,
  Object,
  Number,
  String,
  Boolean,
  isFinite,
};
vm.runInNewContext(snippet, sandbox);
const { DEFAULT, MapCore, polySignedArea, isSimplePolygon, isValidCandidatePolygon } = sandbox.module.exports;

function makeCore(layout) {
  const core = Object.create(MapCore.prototype);
  core.L = JSON.parse(JSON.stringify(layout || DEFAULT));
  core.undoStack = [];
  core.paintCalls = 0;
  core.hintCalls = [];
  core.pushUndo = function() {
    this.undoStack.push(JSON.stringify(this.L));
  };
  core.paint = function() {
    this.paintCalls += 1;
  };
  core.setHint = function(a, b, c) {
    this.hintCalls.push([a, b, c]);
  };
  core.gGuides = {
    innerHTML: "",
    children: [],
    appendChild: function(c) { this.children.push(c); }
  };
  core.el0 = function(tag, attrs) {
    return { tag, attrs, textContent: "" };
  };
  return core;
}

// 1. Pure polygon helper tests
const rect = [[0, 0], [100, 0], [100, 100], [0, 100]];
const rectReversed = [[0, 0], [0, 100], [100, 100], [100, 0]];
const bowtie = [[0, 0], [100, 100], [100, 0], [0, 100]];
const zeroEdge = [[0, 0], [0, 0], [100, 100], [0, 100]];
const foldBack = [[0, 0], [100, 0], [50, 0], [100, 100], [0, 100]];
assert.strictEqual(isSimplePolygon(rect), true);
assert.strictEqual(isSimplePolygon(bowtie), false);
assert.strictEqual(isSimplePolygon(zeroEdge), false);
assert.strictEqual(isSimplePolygon(foldBack), false);
assert.strictEqual(isValidCandidatePolygon(rect, rect), true);
assert.strictEqual(isValidCandidatePolygon(rect, rectReversed), false, "Inverted orientation must be rejected");
assert.strictEqual(isValidCandidatePolygon(rect, bowtie), false, "Self-intersecting polygon must be rejected");

// 2. refLimits() on default Apartment shared corner (400, 400)
const core1 = makeCore(DEFAULT);
const node400 = core1.nodes().get("400,400");
assert.ok(node400 && node400.refs.length === 2, "Expected hallway + bedroom sharing (400, 400)");
const touchedSet = new Set(node400.refs.map((r) => r.room));
const lim = core1.refLimits(node400.refs, touchedSet, 25);
assert.strictEqual(lim.x0, 275, "x0 should be clamped by bedroom left wall 250 + 25");
assert.ok(lim.x1 <= 675 && lim.x1 === 675, "x1 must be <= 675 (bedroom right wall 700 - 25), got " + lim.x1);
assert.strictEqual(lim.y0, 275, "y0 should be clamped by hallway top wall 250 + 25");
assert.ok(lim.y1 <= 775 && lim.y1 === 775, "y1 must be <= 775 (bedroom bottom wall 800 - 25), got " + lim.y1);

// 3. dragVertex() dragging (400, 400) past bottom wall y = 850 clamps to <= 775 without inverting bedroom
const bedOrigArea = polySignedArea(core1.L.rooms.find((r) => r.id === "bedroom").p);
const act1 = { kind: "vtx", refs: node400.refs.map((r) => ({ room: r.room, i: r.i })) };
core1.dragVertex(act1, { x: 400, y: 850 });
const bedAfterBottom = core1.L.rooms.find((r) => r.id === "bedroom");
const hallAfterBottom = core1.L.rooms.find((r) => r.id === "hallway");
assert.ok(bedAfterBottom.p[2][1] <= 775, "Bedroom reflex vertex y must be <= 775, got " + bedAfterBottom.p[2][1]);
assert.strictEqual(bedAfterBottom.p[2][1], 775);
assert.strictEqual(hallAfterBottom.p[3][1], 775);
assert.strictEqual(isSimplePolygon(bedAfterBottom.p), true, "Bedroom must remain simple");
assert.strictEqual(polySignedArea(bedAfterBottom.p) > 0, bedOrigArea > 0, "Bedroom must preserve orientation");

// 4. dragVertex() dragging (400, 400) past right wall x = 900 clamps to <= 675
const coreRight = makeCore(DEFAULT);
const actRight = { kind: "vtx", refs: coreRight.nodes().get("400,400").refs.map((r) => ({ room: r.room, i: r.i })) };
coreRight.dragVertex(actRight, { x: 900, y: 400 });
const bedAfterRight = coreRight.L.rooms.find((r) => r.id === "bedroom");
assert.ok(bedAfterRight.p[2][0] <= 675 && bedAfterRight.p[2][0] === 675);
assert.strictEqual(isSimplePolygon(bedAfterRight.p), true);

// 5. dragVertex() valid drag of (400, 400) keeps all 4 Bedroom lamps in bedroom
const core2 = makeCore(DEFAULT);
const act2 = { kind: "vtx", refs: core2.nodes().get("400,400").refs.map((r) => ({ room: r.room, i: r.i })) };
core2.dragVertex(act2, { x: 425, y: 450 });
const bedLights = core2.roomLights("bedroom").map((l) => l.e).sort();
assert.deepStrictEqual(
  bedLights,
  ["light.bedroom_be1", "light.bedroom_be2", "light.bedroom_be3", "light.bedroom_be4"],
  "All four Bedroom lamps must remain in bedroom"
);
assert.strictEqual(core2.undoStack.length, 1);

// 6. No-op drag (same coordinate) does not pushUndo or repaint
const coreNoop = makeCore(DEFAULT);
const actNoop = { kind: "vtx", refs: coreNoop.nodes().get("400,400").refs.map((r) => ({ room: r.room, i: r.i })) };
coreNoop.dragVertex(actNoop, { x: 400, y: 400 });
assert.strictEqual(coreNoop.undoStack.length, 0, "No-op drag must not pushUndo");
assert.strictEqual(coreNoop.paintCalls, 0, "No-op drag must not repaint");
assert.strictEqual(Boolean(actNoop.pushed), false);

// 7. Edge case: tight neighboring walls producing inverted clamp range (x0 > x1) hold vertex at current coordinate
const tightLayout = {
  meta: { name: "Tight", grid: 25 },
  rooms: [
    { id: "tight", name: "Tight", p: [[80, 0], [100, 0], [100, 100], [120, 100], [120, 200], [80, 200]] }
  ],
  lights: []
};
const coreTight = makeCore(tightLayout);
const tightRefs = [{ room: "tight", i: 2 }];
const tightLim = coreTight.refLimits(tightRefs, new Set(["tight"]), 25);
assert.strictEqual(tightLim.x0, 100, "Inverted x clamp range must hold at current x=100");
assert.strictEqual(tightLim.x1, 100, "Inverted x clamp range must hold at current x=100");
const actTight = { kind: "vtx", refs: tightRefs };
coreTight.dragVertex(actTight, { x: 200, y: 100 });
assert.deepStrictEqual(coreTight.L.rooms[0].p[2], [100, 100], "Vertex must not jump when axis range is inverted");
assert.strictEqual(coreTight.undoStack.length, 0, "Held vertex with no movement must not pushUndo");

// 8. Edge case: freeform diagonal drag crossing an interior edge despite axis bounds is rejected
const diagCrossLayout = {
  meta: { name: "DiagCross", grid: 25 },
  rooms: [
    {
      id: "dc",
      name: "DC",
      p: [[0, 0], [400, 0], [400, 400], [100, 400], [350, 150], [200, 200]]
    }
  ],
  lights: []
};
assert.strictEqual(isSimplePolygon(diagCrossLayout.rooms[0].p), true, "diagCrossLayout must start simple");
const coreDC = makeCore(diagCrossLayout);
const origDC = JSON.stringify(coreDC.L.rooms[0].p);
// Vertex 5 is (200, 200).
// Lower X=100 -> x0=125, Higher X=350 -> x1=325.
// Lower Y=150 -> y0=175, Higher Y=400 -> y1=375.
// Edge 3 is (100, 400) -> (350, 150) (line x + y = 500).
// Moving vertex 5 to (325, 375) crosses edge (100, 400) -> (350, 150) despite staying within axis bounds.
const actDC = { kind: "vtx", refs: [{ room: "dc", i: 5 }] };
coreDC.dragVertex(actDC, { x: 325, y: 375 });
assert.strictEqual(JSON.stringify(coreDC.L.rooms[0].p), origDC, "Crossing diagonal drag must be rejected");
assert.strictEqual(coreDC.undoStack.length, 0, "Rejected crossing drag must not pushUndo");
assert.strictEqual(coreDC.paintCalls, 0, "Rejected crossing drag must not repaint");
assert.strictEqual(Boolean(actDC.pushed), false);

// 9. Normal rectangular room resizing still works
const coreRect = makeCore(DEFAULT);
const livingNode = coreRect.nodes().get("1350,800");
assert.ok(livingNode && livingNode.refs.length === 1);
const actRect = { kind: "vtx", refs: livingNode.refs.map((r) => ({ room: r.room, i: r.i })) };
coreRect.dragVertex(actRect, { x: 1300, y: 750 });
const living = coreRect.L.rooms.find((r) => r.id === "living_room");
assert.strictEqual(coreRect.isRect(living.p), true, "Living room must stay rectangular");
assert.deepStrictEqual(JSON.parse(JSON.stringify(living.p)), [[700, 400], [1300, 400], [1300, 750], [700, 750]]);
assert.strictEqual(coreRect.undoStack.length, 1);
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_chrome56_strict_es5_syntax(self):
        proc = subprocess.run(["node", "--check", AMAP_JS], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        # Check full file has no ?. or ??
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

        # Check our new/modified sections strictly use ES5 (no let, const, =>, backticks, ..., async/await)
        poly_start = src.index("function polySignedArea(")
        poly_end = src.index("class MapCore {")
        drag_start = src.index("  dragVertex(a, w) {")
        drag_end = src.index("  /* ---------- brightness ring ---------- */")
        vtx_start = src.index('      var vtx = ev.target.closest("rect.vtx");')
        vtx_end = src.index('      const lamp = ev.target.closest("g[data-light]");')

        for label, chunk in (
            ("polygon helpers", src[poly_start:poly_end]),
            ("dragVertex + refLimits", src[drag_start:drag_end]),
            ("rect.vtx pointerdown", src[vtx_start:vtx_end]),
        ):
            self.assertIsNone(re.search(r"\b(let|const|async|await)\b", chunk), f"ES6 keyword found in {label}")
            self.assertNotIn("=>", chunk, f"Arrow function found in {label}")
            self.assertNotIn("`", chunk, f"Template literal found in {label}")
            self.assertNotIn("...", chunk, f"Spread/rest operator found in {label}")


class TestAmapVertexDragBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_vtx_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_VTX\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-vtx"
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

    def _open_edit_mode(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        page.click("#bEdit")
        page.wait_for_selector('rect.vtx[data-node="400,400"]')
        return context, page, errors

    def test_vtx_deadzone_ignores_sub_8px_jitter_and_arms_at_8px(self):
        context, page, errors = self._open_edit_mode()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    let saveCalls = 0;
                    const origSave = core.save.bind(core);
                    core.save = function() {
                        saveCalls += 1;
                        return origSave();
                    };

                    const vtx = document.querySelector('rect.vtx[data-node="400,400"]');
                    const r = vtx.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;
                    const beforeLayout = JSON.stringify(core.L);

                    // Test jitter moves from 1px to 7px
                    const jitterResults = [];
                    for (const delta of [1, 4, 7]) {
                        vtx.dispatchEvent(new PointerEvent("pointerdown", {
                            bubbles: true, cancelable: true, button: 0, pointerId: 1,
                            clientX: cx, clientY: cy
                        }));
                        const actAfterDown = {
                            sx: core.act && core.act.sx,
                            sy: core.act && core.act.sy,
                            armed: core.act && core.act.armed,
                            moved: core.act && core.act.moved,
                        };
                        core.svg.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, cancelable: true, pointerId: 1,
                            clientX: cx + delta, clientY: cy
                        }));
                        const actAfterMove = {
                            armed: core.act && core.act.armed,
                            moved: core.act && core.act.moved,
                            pushed: Boolean(core.act && core.act.pushed),
                        };
                        core.svg.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true, cancelable: true, pointerId: 1,
                            clientX: cx + delta, clientY: cy
                        }));
                        jitterResults.push({
                            delta,
                            actAfterDown,
                            actAfterMove,
                            undoLen: core.undoStack.length,
                            saveCalls,
                            layoutUnchanged: JSON.stringify(core.L) === beforeLayout,
                            bedLamps: core.roomLights("bedroom").map((l) => l.e).sort(),
                        });
                    }

                    // Now test >= 8px move (10px -> arms, then move to +40px so snapped coord changes)
                    const vtx2 = document.querySelector('rect.vtx[data-node="400,400"]');
                    const r2 = vtx2.getBoundingClientRect();
                    const cx2 = r2.left + r2.width / 2;
                    const cy2 = r2.top + r2.height / 2;

                    vtx2.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0, pointerId: 2,
                        clientX: cx2, clientY: cy2
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 2,
                        clientX: cx2 + 8, clientY: cy2
                    }));
                    const armedAt8 = Boolean(core.act && core.act.armed);
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 2,
                        clientX: cx2 + 30, clientY: cy2 + 30
                    }));
                    const pushedAfterDrag = Boolean(core.act && core.act.pushed);
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 2,
                        clientX: cx2 + 30, clientY: cy2 + 30
                    }));

                    return {
                        jitterResults,
                        armedAt8,
                        pushedAfterDrag,
                        undoLenAfterDrag: core.undoStack.length,
                        saveCallsAfterDrag: saveCalls,
                        bedPtAfterDrag: core.L.rooms.find((rm) => rm.id === "bedroom").p[2],
                        bedLampsAfterDrag: core.roomLights("bedroom").map((l) => l.e).sort(),
                    };
                }"""
            )
            for jr in result["jitterResults"]:
                self.assertFalse(jr["actAfterDown"]["armed"], f"delta={jr['delta']}: armed should be false on down")
                self.assertFalse(jr["actAfterDown"]["moved"], f"delta={jr['delta']}: moved should be false on down")
                self.assertFalse(jr["actAfterMove"]["armed"], f"delta={jr['delta']}: sub-8px move must not arm")
                self.assertFalse(jr["actAfterMove"]["moved"], f"delta={jr['delta']}: sub-8px move must not mark moved")
                self.assertFalse(jr["actAfterMove"]["pushed"], f"delta={jr['delta']}: sub-8px move must not push undo")
                self.assertEqual(jr["undoLen"], 0, f"delta={jr['delta']}: undoStack must stay empty")
                self.assertEqual(jr["saveCalls"], 0, f"delta={jr['delta']}: save must not be called")
                self.assertTrue(jr["layoutUnchanged"], f"delta={jr['delta']}: layout must not mutate")
                self.assertEqual(
                    jr["bedLamps"],
                    ["light.bedroom_be1", "light.bedroom_be2", "light.bedroom_be3", "light.bedroom_be4"],
                )

            self.assertTrue(result["armedAt8"], "8px move must arm vertex drag")
            self.assertTrue(result["pushedAfterDrag"], "Actual vertex drag must push undo")
            self.assertEqual(result["undoLenAfterDrag"], 1)
            self.assertEqual(result["saveCallsAfterDrag"], 1)
            self.assertNotEqual(result["bedPtAfterDrag"], [400, 400])
            self.assertEqual(
                result["bedLampsAfterDrag"],
                ["light.bedroom_be1", "light.bedroom_be2", "light.bedroom_be3", "light.bedroom_be4"],
            )
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_browser_reflex_corner_drag_clamps_without_inverting_bedroom(self):
        context, page, errors = self._open_edit_mode()
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const node = core.nodes().get("400,400");
                    const lim = core.refLimits(node.refs, new Set(node.refs.map((r) => r.room)), core.grid());

                    const vtx = document.querySelector('rect.vtx[data-node="400,400"]');
                    const r = vtx.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;

                    // Drag (400, 400) far below the bottom wall
                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, cancelable: true, button: 0, pointerId: 3,
                        clientX: cx, clientY: cy
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, cancelable: true, pointerId: 3,
                        clientX: cx, clientY: cy + 500
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, cancelable: true, pointerId: 3,
                        clientX: cx, clientY: cy + 500
                    }));

                    const bed = core.L.rooms.find((rm) => rm.id === "bedroom");
                    return {
                        lim,
                        bedCorner: bed.p[2],
                        undoLen: core.undoStack.length,
                    };
                }"""
            )
            self.assertLessEqual(result["lim"]["x1"], 675)
            self.assertLessEqual(result["lim"]["y1"], 775)
            self.assertLessEqual(result["bedCorner"][1], 775)
            self.assertEqual(result["bedCorner"][1], 775)
            self.assertEqual(result["undoLen"], 1)
            self.assertEqual(errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
