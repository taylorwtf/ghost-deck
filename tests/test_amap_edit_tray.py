import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AMAP_JS = os.path.join(REPO_ROOT, "deck", "amap_es56.js")


class TestAmapEditTray(unittest.TestCase):
    def test_edit_tray_rename_undo_selection_and_keyboard_guard(self):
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
const restStart = src.indexOf("class RestBridge {");
assert.ok(defStart > 0 && icoStart > defStart && polyStart > icoStart && restStart > polyStart);

function makeNode(tag) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    id: "",
    title: "",
    value: "",
    textContent: "",
    style: {},
    dataset: {},
    attrs: {},
    children: [],
    parentNode: null,
    listeners: {},
    _innerHTML: "",
    _innerHTMLClearCount: 0,
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
      toggle(c, f) {
        if (f === undefined) {
          if (this._set.has(c)) this._set.delete(c);
          else this._set.add(c);
        } else if (f) {
          this._set.add(c);
        } else {
          this._set.delete(c);
        }
      }
    },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "id") this.id = String(v);
      if (k === "class") this.className = String(v);
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    },
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatch(type, ev) {
      const list = this.listeners[type] || [];
      for (let i = 0; i < list.length; i++) {
        list[i](ev || { target: this });
      }
      if (type === "click" && typeof this.onclick === "function") {
        this.onclick(ev || { target: this });
      }
    },
    querySelectorAll(sel) {
      const out = [];
      function walk(el) {
        for (let i = 0; i < el.children.length; i++) {
          const ch = el.children[i];
          if (sel === "h2[data-room-id]") {
            if (ch.tagName === "H2" && ch.getAttribute("data-room-id") !== null) {
              out.push(ch);
            }
          } else if (sel === "input") {
            if (ch.tagName === "INPUT") out.push(ch);
          } else if (sel === "button[data-del]") {
            if (ch.tagName === "BUTTON" && ch.getAttribute("data-del") !== null) out.push(ch);
          }
          walk(ch);
        }
      }
      walk(this);
      return out;
    },
    findById(id) {
      if (this.id === id) return this;
      for (let i = 0; i < this.children.length; i++) {
        const found = this.children[i].findById(id);
        if (found) return found;
      }
      return null;
    }
  };
  Object.defineProperty(node, "isConnected", {
    get() {
      let cur = this;
      while (cur.parentNode) cur = cur.parentNode;
      return cur._isRoot === true;
    }
  });
  Object.defineProperty(node, "innerHTML", {
    get() { return this._innerHTML; },
    set(val) {
      this._innerHTML = String(val);
      if (this._innerHTML === "") {
        this._innerHTMLClearCount += 1;
      }
      for (let i = 0; i < this.children.length; i++) {
        this.children[i].parentNode = null;
      }
      this.children = [];
      // Parse simple button markup used by row.innerHTML in buildTrayEdit()
      const btnRe = /<button([^>]*)>([^<]*)<\/button>/g;
      let m;
      while ((m = btnRe.exec(this._innerHTML)) !== null) {
        const b = makeNode("button");
        const attrs = m[1] || "";
        const idM = /id="([^"]+)"/.exec(attrs);
        const clsM = /class="([^"]+)"/.exec(attrs);
        if (idM) b.setAttribute("id", idM[1]);
        if (clsM) b.setAttribute("class", clsM[1]);
        b.textContent = m[2];
        this.appendChild(b);
      }
    }
  });
  return node;
}

const docListeners = {};
const mockDocument = {
  activeElement: null,
  createElement(tag) { return makeNode(tag); },
  addEventListener(type, fn) {
    if (!docListeners[type]) docListeners[type] = [];
    docListeners[type].push(fn);
  },
  removeEventListener(type, fn) {
    if (!docListeners[type]) return;
    docListeners[type] = docListeners[type].filter((f) => f !== fn);
  },
  dispatch(type, ev) {
    const list = docListeners[type] || [];
    for (let i = 0; i < list.length; i++) list[i](ev);
  }
};

const snippet = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  "var P = { ui: '#fff', lamp: '#ff0', faint: '#888', rooms: { living_room: '#345', bedroom: '#456' } };",
  "var HINT_EDIT = 'edit hint';",
  "var HINT_LIVE = 'live hint';",
  "var SVGNS = 'http://www.w3.org/2000/svg';",
  "var KNOWN = {};",
  src.slice(defStart, icoStart),
  src.slice(polyStart, restStart),
  "module.exports = { DEFAULT, MapCore };"
].join("\n");

const sandbox = {
  module: { exports: null },
  document: mockDocument,
  confirm: () => true,
  Math,
  JSON,
  Set,
  Map,
  Array,
  Object,
  Number,
  String,
  Boolean,
  Date,
  isFinite,
};
vm.runInNewContext(snippet, sandbox);
const { MapCore } = sandbox.module.exports;

function makeCore(layout) {
  const core = Object.create(MapCore.prototype);
  core.EDIT = true;
  core.kiosk = false;
  core.selected = null;
  core.undoStack = [];
  core.states = {};
  core.statesLoaded = false;
  core.L = JSON.parse(JSON.stringify(layout || {
    meta: { name: "Test", grid: 25 },
    rooms: [
      { id: "living_room", name: "Living Room", p: [[0, 0], [400, 0], [400, 400], [0, 400]] },
      { id: "bedroom", name: "Bedroom", p: [[500, 0], [900, 0], [900, 400], [500, 400]] }
    ],
    lights: [
      { e: "light.living_lamp", x: 100, y: 100 },
      { e: "light.bed_lamp", x: 600, y: 100 },
      { e: "light.unplaced_lamp", x: 1200, y: 1200 }
    ]
  }));

  const root = makeNode("div");
  root._isRoot = true;
  const tray = makeNode("div");
  tray.setAttribute("id", "tray");
  const trayTitle = makeNode("div");
  trayTitle.setAttribute("id", "trayTitle");
  const bUndo = makeNode("button");
  bUndo.setAttribute("id", "bUndo");
  bUndo.classList.add("hide");
  const hint = makeNode("div");
  hint.setAttribute("id", "hint");
  const bEdit = makeNode("button");
  bEdit.setAttribute("id", "bEdit");
  const bTheme = makeNode("button");
  bTheme.setAttribute("id", "bTheme");
  const bSettings = makeNode("button");
  bSettings.setAttribute("id", "bSettings");
  const bFit = makeNode("button");
  bFit.setAttribute("id", "bFit");
  const bOff = makeNode("button");
  bOff.setAttribute("id", "bOff");
  const bVoice = makeNode("button");
  bVoice.setAttribute("id", "bVoice");

  [tray, trayTitle, bUndo, hint, bEdit, bTheme, bSettings, bFit, bOff, bVoice].forEach((n) => root.appendChild(n));

  core.root = root;
  core.el = function(sel) {
    if (sel && sel.charAt(0) === "#") {
      return root.findById(sel.slice(1));
    }
    return null;
  };
  core.gGuides = makeNode("g");
  core._roomEls = {
    living_room: { lab: { textContent: "Living Room" } },
    bedroom: { lab: { textContent: "Bedroom" } }
  };
  core.saveCalls = 0;
  core.paintCalls = 0;
  core.paintRoomsStaticCalls = 0;
  core.paintRoomsDynamicCalls = 0;
  core.toasts = [];
  core.save = function() { this.saveCalls += 1; };
  core.toast = function(msg) { this.toasts.push(msg); };
  core.paintRoomsStatic = function() { this.paintRoomsStaticCalls += 1; };
  core.paintRoomsDynamic = function() { this.paintRoomsDynamicCalls += 1; };
  core.paint = function() {
    this.paintCalls += 1;
    this.paintRoomsStatic();
    this.paintRoomsDynamic();
    this.paintTray();
  };
  return core;
}

// 1. Rename records undo, updates SVG label & tray h2 in place without clearing #tray or calling paint(),
//    preserves button node identity across blur->click, and undo() restores the previous name.
{
  const core = makeCore();
  core.buildTrayEdit();
  const tray = core.el("#tray");
  assert.strictEqual(tray._innerHTMLClearCount, 1);

  // Verify data-room-id tagging on room lamp group headings (and not on Unplaced)
  const roomHeadings = tray.querySelectorAll("h2[data-room-id]");
  assert.strictEqual(roomHeadings.length, 2, "Expected 2 tagged room headings");
  const livingHeading = roomHeadings.find((h) => h.getAttribute("data-room-id") === "living_room");
  assert.ok(livingHeading && livingHeading.textContent === "Living Room");

  // Capture button references before blur/change to verify they stay attached
  const undoBtnBefore = core.el("#undoTray");
  const delBtnBefore = tray.querySelectorAll("button[data-del]")[0];
  assert.strictEqual(undoBtnBefore.isConnected, true);
  assert.strictEqual(delBtnBefore.isConnected, true);

  // Rename Living Room -> Lounge
  const inputs = tray.querySelectorAll("input");
  assert.strictEqual(inputs.length, 2);
  inputs[0].value = "Lounge";
  inputs[0].dispatch("change", { target: inputs[0] });

  assert.strictEqual(core.L.rooms[0].name, "Lounge");
  assert.strictEqual(core.undoStack.length, 1, "Rename must push an undo snapshot");
  assert.strictEqual(core.el("#bUndo").classList.contains("hide"), false, "#bUndo must be visible after rename");
  assert.strictEqual(core.saveCalls, 1, "Rename must call save()");
  assert.strictEqual(core.paintCalls, 0, "Rename must not call full paint()");
  assert.strictEqual(tray._innerHTMLClearCount, 1, "Rename must not clear tray.innerHTML");
  assert.strictEqual(core._roomEls.living_room.lab.textContent, "Lounge", "SVG room label must update in place");
  assert.strictEqual(livingHeading.textContent, "Lounge", "Matching lamp group heading must update in place");

  // Controls remain attached so a click that caused blur still fires
  assert.strictEqual(undoBtnBefore.isConnected, true, "#undoTray must stay connected after blur/change");
  assert.strictEqual(delBtnBefore.isConnected, true, "Delete button must stay connected after blur/change");
  assert.strictEqual(core.el("#undoTray"), undoBtnBefore);

  // Clicking the preserved #undoTray button reverts the rename and rebuilds tray
  undoBtnBefore.dispatch("click");
  assert.strictEqual(core.L.rooms[0].name, "Living Room", "undo() must restore previous room name");
  assert.strictEqual(core.undoStack.length, 0);
  assert.strictEqual(core.el("#bUndo").classList.contains("hide"), true, "#bUndo must hide when stack empties");
  assert.strictEqual(core.paintCalls, 1, "undo() must rebuild view via paint()");
  const restoredHeading = tray.querySelectorAll("h2[data-room-id]").find((h) => h.getAttribute("data-room-id") === "living_room");
  assert.strictEqual(restoredHeading.textContent, "Living Room");
  assert.strictEqual(tray.querySelectorAll("input")[0].value, "Living Room");
}

// 2. No-op rename (same value and null->empty string) skips pushUndo(), save(), and paint()
{
  const core = makeCore({
    meta: { name: "NullName", grid: 25 },
    rooms: [
      { id: "r1", name: "Studio", p: [[0, 0], [200, 0], [200, 200], [0, 200]] },
      { id: "r2", name: null, p: [[300, 0], [500, 0], [500, 200], [300, 200]] }
    ],
    lights: []
  });
  core.buildTrayEdit();
  const inputs = core.el("#tray").querySelectorAll("input");
  assert.strictEqual(inputs[0].value, "Studio");
  assert.strictEqual(inputs[1].value, "");

  inputs[0].value = "Studio";
  inputs[0].dispatch("change", { target: inputs[0] });
  inputs[1].value = "";
  inputs[1].dispatch("change", { target: inputs[1] });

  assert.strictEqual(core.undoStack.length, 0, "No-op renames must not pushUndo");
  assert.strictEqual(core.saveCalls, 0, "No-op renames must not save");
  assert.strictEqual(core.paintCalls, 0, "No-op renames must not paint");
}

// 3. Fallback when this._roomEls[r.id] is missing calls paintRoomsStatic + paintRoomsDynamic without clearing #tray
{
  const core = makeCore();
  core._roomEls = {};
  core.buildTrayEdit();
  const tray = core.el("#tray");
  const inputs = tray.querySelectorAll("input");
  inputs[0].value = "Den";
  inputs[0].dispatch("change", { target: inputs[0] });

  assert.strictEqual(core.L.rooms[0].name, "Den");
  assert.strictEqual(core.undoStack.length, 1);
  assert.strictEqual(core.paintCalls, 0, "Fallback must not call full paint()");
  assert.strictEqual(core.paintRoomsStaticCalls, 1, "Fallback must call paintRoomsStatic()");
  assert.strictEqual(core.paintRoomsDynamicCalls, 1, "Fallback must call paintRoomsDynamic()");
  assert.strictEqual(tray._innerHTMLClearCount, 1, "Fallback must not clear #tray");
}

// 4. Tray room delete clears this.selected when matching and keeps this.selected when deleting another room
{
  const core = makeCore();
  core.selected = "living_room";
  core.buildTrayEdit();
  const delBtns = core.el("#tray").querySelectorAll("button[data-del]");
  const delBedroom = delBtns.find((b) => b.getAttribute("data-del") === "bedroom");
  delBedroom.dispatch("click");
  assert.strictEqual(core.selected, "living_room", "Deleting a different room must keep this.selected");
  assert.strictEqual(core.L.rooms.length, 1);

  const delLiving = core.el("#tray").querySelectorAll("button[data-del]").find((b) => b.getAttribute("data-del") === "living_room");
  delLiving.dispatch("click");
  assert.strictEqual(core.selected, null, "Deleting the selected room via tray must clear this.selected");
  assert.strictEqual(core.L.rooms.length, 0);
}

// 5. Keyboard Delete / Backspace guard: stale this.selected resets to null without pushing undo; valid deletes room
{
  const core = makeCore();
  core._bindKeydown();

  // Stale selected ID (not in this.L.rooms)
  core.selected = "deleted_room_id";
  mockDocument.dispatch("keydown", { key: "Delete", target: null });
  assert.strictEqual(core.selected, null, "Stale selection must be cleared on Delete");
  assert.strictEqual(core.undoStack.length, 0, "Stale selection must not pushUndo");
  assert.strictEqual(core.saveCalls, 0, "Stale selection must not save");
  assert.strictEqual(core.paintCalls, 0, "Stale selection must not paint");

  // Same for Backspace
  core.selected = "another_stale_id";
  mockDocument.dispatch("keydown", { key: "Backspace", target: null });
  assert.strictEqual(core.selected, null, "Stale selection must be cleared on Backspace");
  assert.strictEqual(core.undoStack.length, 0, "Stale selection must not pushUndo on Backspace");

  // Valid selected room deletes normally
  core.selected = "bedroom";
  mockDocument.dispatch("keydown", { key: "Delete", target: null });
  assert.strictEqual(core.selected, null);
  assert.strictEqual(core.undoStack.length, 1);
  assert.strictEqual(core.saveCalls, 1);
  assert.strictEqual(core.paintCalls, 1);
  assert.strictEqual(core.L.rooms.some((r) => r.id === "bedroom"), false);

  mockDocument.removeEventListener("keydown", core._onKeyDown);
}
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_chrome56_es5_and_no_row_style_gap(self):
        proc = subprocess.run(["node", "--check", AMAP_JS], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        # No row.style.gap in buildTrayEdit() and Chrome 56 margin rule present for tray-tools buttons
        build_start = src.index("  buildTrayEdit() {")
        build_end = src.index("  exportJSON() {")
        build_chunk = src[build_start:build_end]
        self.assertNotIn("row.style.gap", build_chunk)
        self.assertIn('row.className = "tray-tools"', build_chunk)
        self.assertRegex(src, r"\.amap \.tray-tools>button\{[^}]*margin:3px 6px 3px 0")

        # Keyboard delete guard snippet
        key_start = src.index('      if ((key === "Delete" || key === "Backspace") && this.EDIT && this.selected) {')
        key_end = src.index("    };\n    document.addEventListener(\"keydown\", this._onKeyDown);")
        key_chunk = src[key_start:key_end]

        for label, chunk in (("buildTrayEdit", build_chunk), ("keyboard delete guard", key_chunk)):
            # Strip comments and string literals before checking for ES6+ tokens
            stripped = re.sub(r"//[^\n]*", "", chunk)
            stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.S)
            self.assertNotIn("`", stripped, f"Template literal found in {label}")
            stripped = re.sub(r"'(?:\\.|[^'\\])*'", "''", stripped)
            stripped = re.sub(r'"(?:\\.|[^"\\])*"', '""', stripped)
            self.assertIsNone(re.search(r"\b(let|const)\b", stripped), f"let/const found in {label}")
            self.assertNotIn("=>", stripped, f"Arrow function found in {label}")
            self.assertIsNone(re.search(r"\?\.", stripped), f"Optional chaining found in {label}")
            self.assertIsNone(re.search(r"\?\?", stripped), f"Nullish coalescing found in {label}")


if __name__ == "__main__":
    unittest.main()
