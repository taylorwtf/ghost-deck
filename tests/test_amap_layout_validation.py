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
MAP_HTML = os.path.join(DECK_DIR, "map_es56.html")
for p in (DECK_DIR, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deck_server
from test_amap_room_and_all_off import MockHAStateServer


VALID_MINIMAL_LAYOUT = {
    "rooms": [
        {
            "id": "studio",
            "name": "Studio",
            "p": [[100, 100], [500, 100], [500, 400], [100, 400]],
        }
    ],
    "lights": [
        {"e": "light.living_room_lr1", "x": 300, "y": 250, "kind": "spot"},
    ],
}


class TestAmapLayoutValidationUnit(unittest.TestCase):
    def test_validate_layout_unit_cases(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const hasOwnStart = src.indexOf("var __hasOwnProp =");
const defStart = src.indexOf("const DEFAULT =");
const icoStart = src.indexOf("const ico =");
assert.ok(hasOwnStart >= 0 && defStart > hasOwnStart && icoStart > defStart, "Could not slice DEFAULT and validateLayout");

const snippet = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  src.slice(defStart, icoStart),
  "module.exports = { DEFAULT, validateLayout };"
].join("\n");

const sandbox = { module: { exports: null } };
vm.runInNewContext(snippet, sandbox);
const { DEFAULT, validateLayout } = sandbox.module.exports;

// Valid layouts
assert.strictEqual(validateLayout(DEFAULT), true, "DEFAULT must be valid");
assert.strictEqual(validateLayout({
  rooms: [{ id: "r1", name: "Room 1", p: [[0, 0], [100, 0], [100, 100]] }],
  lights: [{ e: "light.one", x: 50, y: 50 }]
}), true, "Minimal layout without optional fields must be valid");
assert.strictEqual(validateLayout({ rooms: [], lights: [] }), true, "Empty rooms and lights arrays are structurally valid");

// Top-level invalid types
for (const bad of [null, undefined, 42, "{}", [], true]) {
  assert.strictEqual(validateLayout(bad), false, "Top-level invalid must fail: " + String(bad));
}
assert.strictEqual(validateLayout({ rooms: "bad", lights: [] }), false);
assert.strictEqual(validateLayout({ rooms: [], lights: "bad" }), false);
assert.strictEqual(validateLayout({ rooms: {} , lights: [] }), false);

// Malformed rooms
const badRooms = [
  [null],
  [[]],
  [{ id: 123, name: "R", p: [[0, 0], [1, 0], [1, 1]] }],
  [{ id: "r1", name: null, p: [[0, 0], [1, 0], [1, 1]] }],
  [{ id: "r1", name: "R" }],
  [{ id: "r1", name: "R", p: null }],
  [{ id: "r1", name: "R", p: [[0, 0], [1, 0]] }],
  [{ id: "r1", name: "R", p: [[0, 0], [1], [1, 1]] }],
  [{ id: "r1", name: "R", p: [[0, 0], [1, 0], [1, "1"]] }],
  [{ id: "r1", name: "R", p: [[0, 0], [NaN, 0], [1, 1]] }],
  [{ id: "r1", name: "R", p: [[0, 0], [Infinity, 0], [1, 1]] }],
];
for (const rooms of badRooms) {
  assert.strictEqual(validateLayout({ rooms, lights: [] }), false, "Malformed rooms must fail: " + JSON.stringify(rooms));
}

// Malformed lights
const badLights = [
  [null],
  [{ e: 42, x: 10, y: 20 }],
  [{ e: "light.a", x: "10", y: 20 }],
  [{ e: "light.a", x: NaN, y: 20 }],
  [{ e: "light.a", x: 10, y: Infinity }],
  [{ e: "light.a", x: 10 }],
];
for (const lights of badLights) {
  assert.strictEqual(validateLayout({ rooms: [], lights }), false, "Malformed lights must fail: " + JSON.stringify(lights));
}

// Optional doors
assert.strictEqual(validateLayout({
  rooms: [],
  lights: [],
  doors: [{ p: [0, 0], q: [50, 0], kind: "swing", side: -1 }]
}), true);
for (const doors of ["bad", [null], [{ p: [0, 0] }], [{ p: [0, "0"], q: [1, 1] }], [{ p: [0, 0], q: [1, 1], side: "1" }], [{ p: [0, 0], q: [1, 1], kind: 5 }]]) {
  assert.strictEqual(validateLayout({ rooms: [], lights: [], doors }), false, "Malformed doors must fail: " + JSON.stringify(doors));
}

// Optional furn
assert.strictEqual(validateLayout({
  rooms: [],
  lights: [],
  furn: [
    { t: "r", x: 0, y: 0, w: 10, h: 20 },
    { t: "d", x: 0, y: 0, w: 10, h: 20 },
    { t: "c", x: 10, y: 10, r: 5 }
  ]
}), true);
for (const furn of [
  "bad",
  [null],
  [{ t: "x", x: 0, y: 0, w: 10, h: 10 }],
  [{ t: "r", x: 0, y: 0, w: 10 }],
  [{ t: "c", x: 0, y: 0 }],
  [{ t: "c", x: 0, y: "0", r: 5 }],
]) {
  assert.strictEqual(validateLayout({ rooms: [], lights: [], furn }), false, "Malformed furn must fail: " + JSON.stringify(furn));
}

// Optional scenes
assert.strictEqual(validateLayout({
  rooms: [],
  lights: [],
  scenes: [{ name: "Evening", rooms: { studio: 40 }, script: { bedroom: "fade" } }]
}), true);
for (const scenes of [
  "bad",
  [null],
  [{ rooms: { studio: 10 } }],
  [{ name: "Bad", rooms: [] }],
  [{ name: "Bad", rooms: { studio: "bright" } }],
  [{ name: "Bad", script: [] }],
  [{ name: "Bad", script: { bedroom: 123 } }],
]) {
  assert.strictEqual(validateLayout({ rooms: [], lights: [], scenes }), false, "Malformed scenes must fail: " + JSON.stringify(scenes));
}

// Optional meta
assert.strictEqual(validateLayout({ rooms: [], lights: [], meta: { name: "Home", grid: 25 } }), true);
assert.strictEqual(validateLayout({ rooms: [], lights: [], meta: null }), false);
assert.strictEqual(validateLayout({ rooms: [], lights: [], meta: { grid: 0 } }), false);
assert.strictEqual(validateLayout({ rooms: [], lights: [], meta: { grid: -10 } }), false);

// Optional hidden
assert.strictEqual(validateLayout({ rooms: [], lights: [], hidden: [] }), true);
assert.strictEqual(validateLayout({ rooms: [], lights: [], hidden: ["switch.unwanted_plug", "light.old_lamp"] }), true);
for (const hidden of [null, "switch.unwanted_plug", {}, [123], [null], ["light.ok", 42]]) {
  assert.strictEqual(validateLayout({ rooms: [], lights: [], hidden }), false, "Malformed hidden must fail: " + JSON.stringify(hidden));
}
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"validateLayout unit test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_merge_entities_hidden_availability_and_null_attrs(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const pStart = src.indexOf("const P =");
const rbStart = src.indexOf("class RestBridge {");
assert.ok(pStart >= 0 && rbStart > pStart, "Could not slice MapCore from amap_es56.js");

const snippet = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  src.slice(pStart, rbStart),
  "module.exports = { DEFAULT, KNOWN, validateLayout, MapCore };"
].join("\n");

function makeEl(tag) {
  return {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    innerHTML: "",
    title: "",
    style: {},
    dataset: {},
    attrs: {},
    children: [],
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); }
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    addEventListener() {},
    appendChild(child) { this.children.push(child); return child; },
    showModal() {}
  };
}

function findButtonsByAttr(node, attr, val, out) {
  out = out || [];
  if (node && node.attrs && node.attrs[attr] === val) out.push(node);
  if (node && Array.isArray(node.children)) {
    for (let i = 0; i < node.children.length; i++) {
      findButtonsByAttr(node.children[i], attr, val, out);
    }
  }
  return out;
}

const sandbox = {
  document: { createElement: (tag) => makeEl(tag) },
  confirm: () => true,
  URL: { createObjectURL: () => "blob:mock" },
  Blob: class {},
  Set,
  Map,
  Date,
  Math,
  JSON,
  Object,
  Array,
  Number,
  String,
  Boolean,
  RegExp,
  module: { exports: null }
};
vm.runInNewContext(snippet, sandbox);
const { DEFAULT, validateLayout, MapCore } = sandbox.module.exports;

function makeCore(layout) {
  const core = Object.create(MapCore.prototype);
  const els = {};
  core.el = (sel) => {
    if (!els[sel]) els[sel] = makeEl("div");
    return els[sel];
  };
  core.L = JSON.parse(JSON.stringify(layout));
  core.states = {};
  core.statesLoaded = false;
  core._prevSigs = null;
  core._animsPending = false;
  core.undoStack = [];
  core.EDIT = true;
  core.gGuides = makeEl("g");
  core._counts = { paint: 0, paintLamps: 0, paintRoomsDynamic: 0, paintTray: 0, paintChips: 0, save: 0 };
  core.save = () => { core._counts.save += 1; };
  core.paint = () => { core._counts.paint += 1; };
  core.paintLamps = () => { core._counts.paintLamps += 1; };
  core.paintRoomsDynamic = () => { core._counts.paintRoomsDynamic += 1; };
  core.paintTray = () => { core._counts.paintTray += 1; };
  core.paintChips = () => { core._counts.paintChips += 1; };
  core.setDay = () => {};
  core.toast = () => {};
  return core;
}

// 1. Availability blip preserves placed lamp coordinates & linear strip geometry and marks unreachable
{
  const stripId = "light.living_room_hue_lightstrip_plus_1";
  const core = makeCore({
    rooms: [{ id: "living_room", name: "Living Room", p: [[0, 0], [600, 0], [600, 500], [0, 500]] }],
    lights: [{ e: stripId, x: 145, y: 275, kind: "linear", x2: 345, y2: 275 }]
  });

  core.setStates({
    [stripId]: { state: "on", attributes: { friendly_name: "TV Strip", available: true } }
  });
  assert.strictEqual(core.unreachable(stripId), false, "Available lamp should be reachable");
  assert.strictEqual(core.isLit(stripId), true, "Available on lamp should be lit");

  // Availability drops to false
  core.setStates({
    [stripId]: { state: "on", attributes: { friendly_name: "TV Strip", available: false } }
  });
  const afterDrop = core.L.lights.find((l) => l.e === stripId);
  assert.ok(afterDrop, "Unavailable lamp must NOT be removed from L.lights");
  assert.strictEqual(afterDrop.x, 145);
  assert.strictEqual(afterDrop.y, 275);
  assert.strictEqual(afterDrop.kind, "linear");
  assert.strictEqual(afterDrop.x2, 345);
  assert.strictEqual(afterDrop.y2, 275);
  assert.strictEqual(core.unreachable(stripId), true, "available === false must be marked unreachable");
  assert.strictEqual(core.isLit(stripId), false, "Unavailable lamp must not be reported as lit");

  // Availability recovers
  core.setStates({
    [stripId]: { state: "on", attributes: { friendly_name: "TV Strip", available: true } }
  });
  const afterRecover = core.L.lights.find((l) => l.e === stripId);
  assert.ok(afterRecover, "Recovered lamp must remain in L.lights");
  assert.strictEqual(afterRecover.x, 145);
  assert.strictEqual(afterRecover.y, 275);
  assert.strictEqual(afterRecover.kind, "linear");
  assert.strictEqual(afterRecover.x2, 345);
  assert.strictEqual(afterRecover.y2, 275);
  assert.strictEqual(core.unreachable(stripId), false, "Recovered lamp should be reachable again");
}

// 2. Edit Mode removal persists entity in L.hidden, prevents re-add on state updates, and supports undo & reset
{
  const plugId = "switch.unwanted_plug";
  const core = makeCore({
    rooms: [{ id: "living_room", name: "Living Room", p: [[0, 0], [600, 0], [600, 500], [0, 500]] }],
    lights: [{ e: "light.living_room_lr1", x: 100, y: 100 }]
  });
  // Legacy layout has no L.hidden initially
  assert.strictEqual(core.L.hidden, undefined);

  core.setStates({
    "light.living_room_lr1": { state: "on", attributes: { friendly_name: "LR1" } },
    [plugId]: { state: "off", attributes: { friendly_name: "Unwanted Plug" } }
  });
  assert.ok(core.L.lights.some((l) => l.e === plugId), "Unknown switch should be merged initially");

  // Remove plug via Edit Mode tray button
  core.buildTrayEdit();
  const rmButtons = findButtonsByAttr(core.el("#tray"), "data-rm", plugId);
  assert.strictEqual(rmButtons.length, 1, "Expected remove button for unwanted plug");
  rmButtons[0].onclick();

  assert.strictEqual(core.L.lights.some((l) => l.e === plugId), false, "Removed entity must leave L.lights");
  assert.deepStrictEqual(Array.from(core.L.hidden), [plugId], "Removed entity must be recorded in L.hidden");
  assert.strictEqual(validateLayout(core.L), true, "Layout with L.hidden must pass validateLayout");

  // Trigger another state update; mergeEntities must NOT resurrect the hidden entity
  core.setStates({
    "light.living_room_lr1": { state: "off", attributes: { friendly_name: "LR1" } },
    [plugId]: { state: "on", attributes: { friendly_name: "Unwanted Plug" } }
  });
  assert.strictEqual(core.L.lights.some((l) => l.e === plugId), false, "Hidden entity must stay hidden across setStates");

  // Removing an entity already in L.hidden does not duplicate entries
  core.L.lights.push({ e: plugId, x: 50, y: 50 });
  core.buildTrayEdit();
  const rmAgain = findButtonsByAttr(core.el("#tray"), "data-rm", plugId);
  rmAgain[0].onclick();
  assert.deepStrictEqual(Array.from(core.L.hidden), [plugId], "L.hidden must not contain duplicate IDs");

  // Undo twice: first undoes the second removal, second undoes the original removal
  core.undo();
  core.undo();
  assert.ok(core.L.lights.some((l) => l.e === plugId), "Undo must restore removed entity to L.lights");
  assert.strictEqual(core.L.hidden, undefined, "Undo must revert L.hidden to prior state");

  // Remove again, then reset to DEFAULT clears L.hidden so entity can be discovered again
  core.buildTrayEdit();
  findButtonsByAttr(core.el("#tray"), "data-rm", plugId)[0].onclick();
  assert.deepStrictEqual(Array.from(core.L.hidden), [plugId]);
  core.el("#reset").onclick();
  assert.strictEqual(core.L.hidden, undefined, "Reset to DEFAULT must clear L.hidden");
  core.mergeEntities();
  assert.ok(core.L.lights.some((l) => l.e === plugId), "After reset, previously hidden entity can be rediscovered");
}

// 3. Null and undefined attributes must not abort setStates() before UI paint
{
  const core = makeCore({
    rooms: [{ id: "studio", name: "Studio", p: [[0, 0], [400, 0], [400, 400], [0, 400]] }],
    lights: [{ e: "light.existing_null", x: 100, y: 100 }]
  });

  core.setStates({
    "light.existing_null": { state: "on", attributes: null },
    "light.new_null": { state: "on", attributes: null },
    "switch.new_undef": { state: "off" }
  });

  assert.strictEqual(core._counts.paintLamps, 1, "setStates must reach paintLamps even when attributes is null/undefined");
  assert.ok(core.L.lights.some((l) => l.e === "light.new_null"), "New light with null attributes must be merged");
  assert.ok(core.L.lights.some((l) => l.e === "switch.new_undef"), "New switch with undefined attributes must be merged");
  assert.strictEqual(core.nameFor("light.existing_null"), "existing_null", "nameFor must fall back cleanly when attributes is null");
  assert.strictEqual(core.nameFor("switch.new_undef"), "new_undef", "nameFor must fall back cleanly when attributes is undefined");
  assert.strictEqual(core.unreachable("light.existing_null"), false, "unreachable must handle null attributes");
  assert.strictEqual(core.unreachable("switch.new_undef"), false, "unreachable must handle undefined attributes");
}
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"mergeEntities/hidden/null-attrs test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_can_dim_gates_brightness_labels_sheets_drag_and_turn_on(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const pStart = src.indexOf("const P =");
const rbStart = src.indexOf("class RestBridge {");
assert.ok(pStart >= 0 && rbStart > pStart, "Could not slice MapCore from amap_es56.js");

const snippet = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  src.slice(pStart, rbStart),
  "module.exports = { MapCore };"
].join("\n");

function makeNode(tag) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    innerHTML: "",
    style: {},
    dataset: {},
    attrs: {},
    children: [],
    parentNode: null,
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, on) { if (on) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); }
    },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "class") this.className = String(v);
      if (k === "id") this.id = String(v);
      if (k === "data-light") this.dataset.light = String(v);
      if (k === "data-room") this.dataset.room = String(v);
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(child) {
      if (child.parentNode && child.parentNode !== this) {
        child.parentNode.removeChild(child);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, child);
      else this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
    },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    addEventListener(ev, fn) {
      this._listeners = this._listeners || {};
      this._listeners[ev] = this._listeners[ev] || [];
      this._listeners[ev].push(fn);
    }
  };
  return node;
}

const store = {};
const sandbox = {
  SVGNS: "http://www.w3.org/2000/svg",
  escHtml: (s) => String(s),
  document: {
    createElement: (tag) => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
    createTextNode: (t) => ({ nodeType: 3, textContent: String(t) })
  },
  localStorage: {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; }
  },
  setTimeout: () => 0,
  clearTimeout: () => {},
  Set,
  Map,
  Date,
  Math,
  JSON,
  Object,
  Array,
  Number,
  String,
  Boolean,
  RegExp,
  isFinite,
  parseInt,
  module: { exports: null }
};
vm.runInNewContext(snippet, sandbox);
const { MapCore } = sandbox.module.exports;

function makeCore() {
  const core = Object.create(MapCore.prototype);
  const els = {};
  core.el = (sel) => {
    if (!els[sel]) els[sel] = makeNode("div");
    return els[sel];
  };
  core.wrap = makeNode("div");
  core.svg = makeNode("svg");
  core.svg.clientWidth = 1000;
  core.gDefs = makeNode("defs");
  core.gRooms = makeNode("g");
  core.gHalo = makeNode("g");
  core.gLamps = makeNode("g");
  core.gEdit = makeNode("g");
  core.gGuides = makeNode("g");
  core.VB = { x: 0, y: 0, w: 1000, h: 600 };
  core.BASE = { x: 0, y: 0, w: 1000, h: 600 };
  core.EDIT = false;
  core.statesLoaded = true;
  core.anims = new Map();
  core._prevSigs = null;
  core.L = {
    rooms: [
      { id: "mixed", name: "Mixed Room", p: [[0, 0], [300, 0], [300, 300], [0, 300]] },
      { id: "relay_only", name: "Relay Room", p: [[320, 0], [620, 0], [620, 300], [320, 300]] }
    ],
    lights: [
      { e: "light.dim_bulb", x: 100, y: 100 },
      { e: "light.closet_relay", x: 150, y: 150 },
      { e: "switch.desk_plug", x: 200, y: 200 },
      { e: "switch.fan_plug", x: 420, y: 100 },
      { e: "light.pantry_onoff", x: 470, y: 150 },
      { e: "switch.dead_plug", x: 520, y: 200 }
    ]
  };
  core.states = {
    "light.dim_bulb": {
      state: "on",
      attributes: { friendly_name: "Dim Bulb", brightness: 153, supported_color_modes: ["brightness"] }
    },
    "light.closet_relay": {
      state: "on",
      attributes: { friendly_name: "Closet Relay", supported_color_modes: ["onoff"] }
    },
    "switch.desk_plug": {
      state: "on",
      attributes: { friendly_name: "Desk Plug" }
    },
    "switch.fan_plug": {
      state: "on",
      attributes: { friendly_name: "Fan Plug" }
    },
    "light.pantry_onoff": {
      state: "off",
      attributes: { friendly_name: "Pantry", supported_color_modes: ["onoff"] }
    },
    "switch.dead_plug": {
      state: "on",
      attributes: { friendly_name: "Dead Plug", available: false }
    },
    "light.unknown_only": {
      state: "on",
      attributes: { friendly_name: "Unknown Only", supported_color_modes: ["unknown"] }
    },
    "light.legacy_dim": {
      state: "on",
      attributes: { friendly_name: "Legacy Dim", brightness: 128 }
    },
    "light.legacy_onoff": {
      state: "on",
      attributes: { friendly_name: "Legacy OnOff" }
    },
    "light.rgb_bulb": {
      state: "on",
      attributes: { friendly_name: "RGB Bulb", brightness: 255, supported_color_modes: ["color_temp", "hs"] }
    }
  };
  return core;
}

(async () => {
  const core = makeCore();

  // 1. canDim() capability detection
  assert.strictEqual(core.canDim("light.dim_bulb"), true);
  assert.strictEqual(core.canDim("light.rgb_bulb"), true);
  assert.strictEqual(core.canDim("light.legacy_dim"), true);
  assert.strictEqual(core.canDim("light.closet_relay"), false);
  assert.strictEqual(core.canDim("light.pantry_onoff"), false);
  assert.strictEqual(core.canDim("light.unknown_only"), false);
  assert.strictEqual(core.canDim("light.legacy_onoff"), false);
  assert.strictEqual(core.canDim("switch.desk_plug"), false);
  assert.strictEqual(core.canDim("switch.fan_plug"), false);
  assert.strictEqual(core.canDim("light.missing_entity"), false);

  // 2. brightness() returns 100 for lit non-dimmable entities and 0 when off
  assert.strictEqual(core.brightness("light.dim_bulb"), 60);
  assert.strictEqual(core.brightness("light.closet_relay"), 100);
  assert.strictEqual(core.brightness("switch.desk_plug"), 100);
  assert.strictEqual(core.brightness("light.pantry_onoff"), 0);

  // 3. paintLamps() renders "on" labels and full SVG arcs for lit non-dimmable entities
  core.paintRoomsStatic();
  core.paintLamps();
  assert.strictEqual(core._lampEls["light.dim_bulb"].lbl.textContent, "Dim Bulb 60%");
  assert.strictEqual(core._lampEls["light.closet_relay"].lbl.textContent, "Closet Relay on");
  assert.strictEqual(core._lampEls["switch.desk_plug"].lbl.textContent, "Desk Plug on");
  assert.strictEqual(core._lampEls["light.pantry_onoff"].lbl.textContent, "Pantry");
  assert.strictEqual(core._lampEls["switch.dead_plug"].lbl.textContent, "Dead Plug \xB7 no link");
  assert.strictEqual(core._lampEls["light.closet_relay"].arc.getAttribute("stroke-dasharray"), "119.4 119.4");
  assert.strictEqual(core._lampEls["switch.desk_plug"].arc.getAttribute("stroke-dasharray"), "119.4 119.4");
  assert.strictEqual(core._lampEls["switch.dead_plug"].arc.getAttribute("display"), "none");

  // 4. paintTray() renders "on" subtitles with 100% lvl bar width for lit non-dimmable items
  core.paintTray();
  assert.strictEqual(core._trayEls.items["light.dim_bulb"].sub.textContent, "60%");
  assert.strictEqual(core._trayEls.items["light.dim_bulb"].lvl.style.width, "60%");
  assert.strictEqual(core._trayEls.items["light.closet_relay"].sub.textContent, "on");
  assert.strictEqual(core._trayEls.items["light.closet_relay"].lvl.style.width, "100%");
  assert.strictEqual(core._trayEls.items["switch.desk_plug"].sub.textContent, "on");
  assert.strictEqual(core._trayEls.items["switch.desk_plug"].lvl.style.width, "100%");
  assert.strictEqual(core._trayEls.items["light.pantry_onoff"].sub.textContent, "off");
  assert.strictEqual(core._trayEls.items["switch.dead_plug"].sub.textContent, "no link");

  // 5. paintRoomsDynamic() averages dimmable lit entities only and shows "X/Y on" for on-off-only rooms
  core.paintRoomsDynamic();
  assert.strictEqual(core._roomEls["mixed"].stat.textContent, "3/3 \xB7 60%");
  assert.strictEqual(core._roomEls["relay_only"].stat.textContent, "1/3 on");

  // 6. openRoomSheet() averages dimmable lit entities only and hides dimmer controls for on-off-only rooms
  const boundBars = [];
  core.bindBar = (sel, start) => { boundBars.push({ sel, start }); };
  core.bindSheetButtons = () => {};

  core.openRoomSheet("mixed");
  const mixedHtml = core.el("#sheet").innerHTML;
  assert.ok(mixedHtml.includes('id="barR"'), "Mixed room sheet should include #barR");
  assert.ok(mixedHtml.includes('data-act="25"'), "Mixed room sheet should include 25% preset");
  assert.ok(mixedHtml.includes("width:60%"), "Mixed room sheet #barR should use dimmable-only average (60%)");
  assert.strictEqual(boundBars.length, 1);
  assert.strictEqual(boundBars[0].sel, "#barR");
  assert.strictEqual(boundBars[0].start, 60);

  boundBars.length = 0;
  core.openRoomSheet("relay_only");
  const relayHtml = core.el("#sheet").innerHTML;
  assert.ok(relayHtml.includes("1/3 on"), "Relay room sheet should show 1/3 on");
  assert.ok(!relayHtml.includes('id="barR"'), "Relay-only room sheet must omit #barR");
  assert.ok(!relayHtml.includes('data-act="25"'), "Relay-only room sheet must omit 25% preset");
  assert.ok(!relayHtml.includes('data-act="50"'), "Relay-only room sheet must omit 50% preset");
  assert.ok(!relayHtml.includes('data-act="100"'), "Relay-only room sheet must omit 100% preset");
  assert.strictEqual(boundBars.length, 0, "Relay-only room sheet must not bind #barR");

  // 7. openLightSheet() shows "on" without % and omits #barB & presets for non-dimmable entities
  boundBars.length = 0;
  core.openLightSheet("light.closet_relay");
  const relaySheet = core.el("#sheet").innerHTML;
  assert.ok(relaySheet.includes("Mixed Room \xB7 on</span>"), "On-off light sheet header should show 'on' without %");
  assert.ok(!relaySheet.includes('id="barB"'), "On-off light sheet must omit #barB");
  assert.ok(!relaySheet.includes('data-act="25"'), "On-off light sheet must omit 25% button");
  assert.ok(!relaySheet.includes('data-act="50"'), "On-off light sheet must omit 50% button");
  assert.ok(!relaySheet.includes('data-act="100"'), "On-off light sheet must omit 100% button");
  assert.strictEqual(boundBars.length, 0, "On-off light sheet must not bind #barB");

  boundBars.length = 0;
  core.openLightSheet("light.dim_bulb");
  const dimSheet = core.el("#sheet").innerHTML;
  assert.ok(dimSheet.includes("Mixed Room \xB7 on 60%</span>"), "Dimmable light sheet header should show 'on 60%'");
  assert.ok(dimSheet.includes('id="barB"'), "Dimmable light sheet must render #barB");
  assert.ok(dimSheet.includes('data-act="25"'), "Dimmable light sheet must render 25% button");
  assert.strictEqual(boundBars.length, 1);
  assert.strictEqual(boundBars[0].sel, "#barB");

  // 8. turnOn() omits brightness (and transition) for non-dimmable light.* and switch.*
  const calls = [];
  core.call = async (svc, data) => { calls.push({ svc, data: Object.assign({}, data) }); return true; };
  store.amap_bmode = "transition";
  await core.turnOn("light.closet_relay", 50);
  await core.turnOn("switch.desk_plug", 50);
  await core.turnOn("light.dim_bulb", 50);
  assert.deepStrictEqual(calls[0], { svc: "turn_on", data: { entity_id: "light.closet_relay" } });
  assert.deepStrictEqual(calls[1], { svc: "turn_on", data: { entity_id: "switch.desk_plug" } });
  assert.deepStrictEqual(calls[2], { svc: "turn_on", data: { entity_id: "light.dim_bulb", brightness: 127, transition: 0.4 } });

  // 9. Vertical drag on non-dimmable lamp pans map instead of entering bright mode
  let ringStarted = false;
  core.startRing = () => { ringStarted = true; };
  core.applyVB = () => {};
  core.cap = () => {};
  core.bindPointer();
  const onDown = core.svg._listeners.pointerdown[0];
  const onMove = core.svg._listeners.pointermove[0];
  const fakeLamp = { dataset: { light: "light.closet_relay" }, classList: { add() {} } };
  onDown({
    button: 0,
    pointerId: 1,
    pointerType: "mouse",
    clientX: 100,
    clientY: 100,
    target: { closest: (sel) => (sel === "g[data-light]" ? fakeLamp : null) }
  });
  onMove({ clientX: 100, clientY: 140 });
  assert.strictEqual(ringStarted, false, "Vertical drag on on-off light must not start brightness ring");
  assert.strictEqual(core.act.mode, "pan", "Vertical drag on on-off light must pan map instead");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"canDim unit test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_rest_bridge_unpack_and_pull_layout_validation(self):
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
const rbStart = src.indexOf("class RestBridge {");
const rbEnd = src.indexOf("class HassBridge {");
assert.ok(defStart > 0 && icoStart > defStart && rbStart > icoStart && rbEnd > rbStart);

const code = [
  "var __hasOwnProp = Object.prototype.hasOwnProperty;",
  src.slice(defStart, icoStart),
  src.slice(rbStart, rbEnd),
  "module.exports = { DEFAULT, validateLayout, RestBridge };"
].join("\n");

const store = {};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const sandbox = {
  localStorage,
  document: { hidden: false, addEventListener: () => {} },
  location: { origin: "http://127.0.0.1:8400", search: "" },
  URLSearchParams,
  fetch: () => Promise.reject(new Error("unused")),
  WebSocket: class {},
  setTimeout,
  clearTimeout,
  module: { exports: null },
};
vm.runInNewContext(code, sandbox);
const { DEFAULT, RestBridge } = sandbox.module.exports;

const wrapCard = (obj) => ({
  views: [{ cards: [{ type: "markdown", content: JSON.stringify(obj) }] }]
});

// unpack rejects malformed layouts
assert.strictEqual(
  RestBridge.unpack(wrapCard({ __kind: RestBridge.STORE_MARK, layout: { rooms: "bad", lights: [] } })),
  null,
  "unpack must reject non-array rooms"
);
assert.strictEqual(
  RestBridge.unpack(wrapCard({ __kind: RestBridge.STORE_MARK, layout: { rooms: [{ id: "r1", name: "R", p: null }], lights: [] } })),
  null,
  "unpack must reject room with null polygon"
);
assert.strictEqual(
  RestBridge.unpack(wrapCard({ __kind: RestBridge.STORE_MARK, layout: { rooms: [], lights: [] } })),
  null,
  "unpack must reject empty rooms"
);

// unpack accepts valid layout
const validRemote = {
  meta: { name: "Remote", grid: 25, planRev: DEFAULT.meta.planRev },
  rooms: [{ id: "studio", name: "Studio", p: [[0, 0], [300, 0], [300, 300], [0, 300]] }],
  lights: [{ e: "light.living_room_lr1", x: 150, y: 150 }]
};
const unpacked = RestBridge.unpack(wrapCard({ __kind: RestBridge.STORE_MARK, at: "2026-01-01T00:00:00Z", layout: validRemote }));
assert.ok(unpacked && unpacked.layout.rooms[0].id === "studio", "unpack must accept valid layout");

// pullLayout ignores corrupt local amap_layout even if local timestamp is newer
store.amap_origin = "http://ha.local:8123";
store.hassTokens = JSON.stringify({ access_token: "tok" });
store.amap_layout = JSON.stringify({ rooms: [{ id: "bad", name: "Bad", p: "not-poly" }], lights: [] });
store.amap_layout_at = String(Date.now() + 60000);

let painted = 0;
const core = {
  states: {},
  L: JSON.parse(JSON.stringify(DEFAULT)),
  setBridge: () => {},
  setConn: () => {},
  setStates: () => {},
  paint: () => { painted += 1; },
  toast: () => {},
};
// Prevent constructor connect() side effects
const origConnect = RestBridge.prototype.connect;
RestBridge.prototype.connect = function() {};
const bridge = new RestBridge(core);
RestBridge.prototype.connect = origConnect;
bridge.connected = true;
bridge.callWS = async () => wrapCard({
  __kind: RestBridge.STORE_MARK,
  at: "2026-01-01T00:00:00Z",
  layout: validRemote
});

bridge.pullLayout().then(() => {
  assert.strictEqual(core.L.rooms[0].id, "studio", "pullLayout must ignore corrupt local layout and apply valid remote layout");
  assert.strictEqual(painted, 1, "pullLayout must paint remote layout once");
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"RestBridge validation test failed:\n{proc.stdout}\n{proc.stderr}")


class TestAmapLayoutImportAndStartupRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_layout_test_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_LAYOUT\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-layout-validation"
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

    def _new_page(self, init_script=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        if init_script:
            context.add_init_script(init_script)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        return context, page, errors

    def test_malformed_import_rejected_without_mutating_state_or_storage(self):
        context, page, errors = self._new_page()
        try:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")

            before = page.evaluate("""() => ({
                layoutJson: JSON.stringify(window.amap.core.L),
                stored: localStorage.getItem("amap_layout"),
                undoLen: window.amap.core.undoStack.length,
                roomCount: document.querySelectorAll("polygon.room").length,
            })""")
            self.assertIsNone(before["stored"])
            self.assertEqual(before["undoLen"], 0)
            self.assertEqual(before["roomCount"], 8)

            # Open import dialog
            page.evaluate('() => document.querySelector("#dlgImport").showModal()')

            malformed_payloads = [
                "{not valid json",
                json.dumps({"rooms": "not-an-array", "lights": []}),
                json.dumps({"rooms": [{"id": "bad", "name": "Bad", "p": None}], "lights": []}),
                json.dumps({"rooms": [{"id": "bad", "name": "Bad", "p": [[0, 0], [100, 0]]}], "lights": []}),
                json.dumps({"rooms": [{"id": "ok", "name": "Ok", "p": [[0, 0], [100, 0], [100, 100]]}], "lights": [{"e": "light.a", "x": "10", "y": 20}]}),
                json.dumps({"rooms": [{"id": "ok", "name": "Ok", "p": [[0, 0], [100, 0], [100, 100]]}], "lights": [], "doors": [{"p": [0, 0]}]}),
                json.dumps({"rooms": [{"id": "ok", "name": "Ok", "p": [[0, 0], [100, 0], [100, 100]]}], "lights": [], "furn": [{"t": "bad", "x": 0, "y": 0}]}),
                json.dumps({"rooms": [{"id": "ok", "name": "Ok", "p": [[0, 0], [100, 0], [100, 100]]}], "lights": [], "scenes": [{"name": 123}]}),
            ]

            for payload in malformed_payloads:
                page.fill("#jsonIn", payload)
                page.click("#doImport")
                page.wait_for_function('() => document.querySelector("#toast").textContent === "invalid layout JSON"')
                after = page.evaluate("""() => ({
                    layoutJson: JSON.stringify(window.amap.core.L),
                    stored: localStorage.getItem("amap_layout"),
                    undoLen: window.amap.core.undoStack.length,
                    undoHidden: document.querySelector("#bUndo").classList.contains("hide"),
                    dialogOpen: document.querySelector("#dlgImport").open,
                    roomCount: document.querySelectorAll("polygon.room").length,
                })""")
                self.assertEqual(after["layoutJson"], before["layoutJson"], f"State mutated for payload: {payload}")
                self.assertIsNone(after["stored"], f"localStorage mutated for payload: {payload}")
                self.assertEqual(after["undoLen"], 0, f"undoStack mutated for payload: {payload}")
                self.assertTrue(after["undoHidden"])
                self.assertTrue(after["dialogOpen"])
                self.assertEqual(after["roomCount"], 8)

            # Render failure rollback: valid JSON passes validateLayout, paint() throws once -> must roll back & not save
            page.evaluate("""() => {
                const core = window.amap.core;
                const origPaint = core.paint.bind(core);
                let threw = false;
                core.paint = function() {
                    if (!threw) {
                        threw = true;
                        throw new Error("simulated paint crash");
                    }
                    return origPaint();
                };
            }""")
            page.fill("#jsonIn", json.dumps(VALID_MINIMAL_LAYOUT))
            page.click("#doImport")
            page.wait_for_function('() => document.querySelector("#toast").textContent === "invalid layout JSON"')

            after_rollback = page.evaluate("""() => ({
                layoutJson: JSON.stringify(window.amap.core.L),
                stored: localStorage.getItem("amap_layout"),
                undoLen: window.amap.core.undoStack.length,
                undoHidden: document.querySelector("#bUndo").classList.contains("hide"),
                roomCount: document.querySelectorAll("polygon.room").length,
            })""")
            self.assertEqual(after_rollback["layoutJson"], before["layoutJson"])
            self.assertIsNone(after_rollback["stored"])
            self.assertEqual(after_rollback["undoLen"], 0)
            self.assertTrue(after_rollback["undoHidden"])
            self.assertEqual(after_rollback["roomCount"], 8)

            # Valid custom layout import (without optional doors, furn, scenes, meta) succeeds and saves
            page.fill("#jsonIn", json.dumps(VALID_MINIMAL_LAYOUT))
            page.click("#doImport")
            page.wait_for_function('() => !document.querySelector("#dlgImport").open')

            after_valid = page.evaluate("""() => ({
                roomIds: window.amap.core.L.rooms.map((r) => r.id),
                stored: JSON.parse(localStorage.getItem("amap_layout") || "null"),
                undoLen: window.amap.core.undoStack.length,
                roomCount: document.querySelectorAll("polygon.room").length,
            })""")
            self.assertEqual(after_valid["roomIds"], ["studio"])
            self.assertEqual(after_valid["stored"]["rooms"][0]["id"], "studio")
            self.assertEqual(after_valid["undoLen"], 1)
            self.assertEqual(after_valid["roomCount"], 1)

            # Undo restores previous default layout
            page.evaluate("() => window.amap.core.undo()")
            self.assertEqual(page.evaluate("() => window.amap.core.L.rooms.length"), 8)
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_startup_recovery_from_corrupt_local_storage(self):
        corrupt_payloads = [
            json.dumps({"rooms": [{"id": "broken", "name": "Broken", "p": None}], "lights": []}),
            json.dumps({"rooms": "not-an-array", "lights": []}),
            "{corrupt-json",
        ]
        for idx, raw in enumerate(corrupt_payloads):
            init_script = f"localStorage.setItem('amap_layout', {json.dumps(raw)});"
            context, page, errors = self._new_page(init_script=init_script)
            try:
                page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}", wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.bridge && window.amapIntent)")
                state = page.evaluate("""() => ({
                    roomCount: window.amap.core.L.rooms.length,
                    domRooms: document.querySelectorAll("polygon.room").length,
                    domLamps: document.querySelectorAll("g.lamp").length,
                    hasBridge: Boolean(window.amap.bridge),
                    intentRooms: window.amapIntent.rooms().length,
                })""")
                self.assertEqual(state["roomCount"], 8, f"case {idx}")
                self.assertEqual(state["domRooms"], 8, f"case {idx}")
                self.assertEqual(state["domLamps"], 17, f"case {idx}")
                self.assertTrue(state["hasBridge"], f"case {idx}")
                self.assertEqual(state["intentRooms"], 8, f"case {idx}")
                self.assertEqual(errors, [], f"case {idx} had uncaught page errors: {errors}")
            finally:
                context.close()

    def test_startup_preserves_default_scenes_when_omitted(self):
        init_script = f"localStorage.setItem('amap_layout', {json.dumps(json.dumps(VALID_MINIMAL_LAYOUT))});"
        context, page, errors = self._new_page(init_script=init_script)
        try:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")
            state = page.evaluate("""() => ({
                roomIds: window.amap.core.L.rooms.map((r) => r.id),
                sceneNames: (window.amap.core.L.scenes || []).map((s) => s.name),
            })""")
            self.assertEqual(state["roomIds"], ["studio"])
            self.assertEqual(state["sceneNames"], ["Goodnight", "Movie"])
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_startup_paint_exception_recovers_to_default_and_handles_remove_item_error(self):
        for throw_on_remove in (False, True):
            remove_patch = """
                const origRemove = Storage.prototype.removeItem;
                Storage.prototype.removeItem = function(k) {
                    if (k === "amap_layout") throw new Error("SecurityError: restricted storage");
                    return origRemove.call(this, k);
                };
            """ if throw_on_remove else ""
            init_script = f"""
                localStorage.setItem('amap_layout', {json.dumps(json.dumps(VALID_MINIMAL_LAYOUT))});
                {remove_patch}
                const origSetAttr = Element.prototype.setAttribute;
                let crashedOnce = false;
                Element.prototype.setAttribute = function(name, val) {{
                    if (!crashedOnce && name === "id" && val === "clip-studio") {{
                        crashedOnce = true;
                        throw new Error("simulated startup paint crash");
                    }}
                    return origSetAttr.call(this, name, val);
                }};
            """
            context, page, errors = self._new_page(init_script=init_script)
            try:
                page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}", wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.bridge && window.amapIntent)")
                state = page.evaluate("""() => ({
                    roomCount: window.amap.core.L.rooms.length,
                    domRooms: document.querySelectorAll("polygon.room").length,
                    domLamps: document.querySelectorAll("g.lamp").length,
                    stored: localStorage.getItem("amap_layout"),
                    toast: document.querySelector("#toast").textContent,
                })""")
                self.assertEqual(state["roomCount"], 8)
                self.assertEqual(state["domRooms"], 8)
                self.assertEqual(state["domLamps"], 17)
                if not throw_on_remove:
                    self.assertIsNone(state["stored"])
                self.assertIn("restored default", state["toast"].lower())
                self.assertEqual(errors, [])
            finally:
                context.close()

    def test_chrome56_syntax_compatibility(self):
        proc = subprocess.run(["node", "--check", AMAP_JS], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")
        with open(AMAP_JS, "r", encoding="utf-8") as f:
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

    def test_chrome56_file_import_polyfill_and_fallback(self):
        init_script = """
            delete Blob.prototype.text;
            delete File.prototype.text;
        """
        payload_str = json.dumps(VALID_MINIMAL_LAYOUT)
        payload_bytes = payload_str.encode("utf-8")
        context, page, errors = self._new_page(init_script=init_script)
        try:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")

            # Verify map_es56.html installed the Blob.prototype.text polyfill
            self.assertEqual(page.evaluate("() => typeof Blob.prototype.text"), "function")

            # Open import dialog and select a valid JSON layout file
            page.evaluate('() => document.querySelector("#dlgImport").showModal()')
            page.set_input_files(
                "#fileIn",
                {"name": "layout.json", "mimeType": "application/json", "buffer": payload_bytes},
            )
            page.wait_for_function(
                "(expected) => document.querySelector('#jsonIn').value === expected",
                arg=payload_str,
            )
            self.assertEqual(page.evaluate("() => document.querySelector('#fileIn').value"), "")

            # Empty UTF-8 file should resolve to "" without crashing
            page.set_input_files(
                "#fileIn",
                {"name": "empty.json", "mimeType": "application/json", "buffer": b""},
            )
            page.wait_for_function("() => document.querySelector('#jsonIn').value === ''")

            # Re-selecting the same filename triggers onchange again because #fileIn.value was cleared
            page.set_input_files(
                "#fileIn",
                {"name": "layout.json", "mimeType": "application/json", "buffer": payload_bytes},
            )
            page.wait_for_function(
                "(expected) => document.querySelector('#jsonIn').value === expected",
                arg=payload_str,
            )

            # Import the loaded layout and verify it applies cleanly
            page.click("#doImport")
            page.wait_for_function('() => !document.querySelector("#dlgImport").open')
            self.assertEqual(
                page.evaluate("() => window.amap.core.L.rooms.map((r) => r.id)"),
                ["studio"],
            )

            # Also test readFileText() FileReader fallback directly by deleting Blob/File .text after load
            page.evaluate("""() => {
                delete Blob.prototype.text;
                delete File.prototype.text;
                document.querySelector("#jsonIn").value = "";
                document.querySelector("#dlgImport").showModal();
            }""")
            self.assertEqual(page.evaluate("() => typeof Blob.prototype.text"), "undefined")
            page.set_input_files(
                "#fileIn",
                {"name": "layout.json", "mimeType": "application/json", "buffer": payload_bytes},
            )
            page.wait_for_function(
                "(expected) => document.querySelector('#jsonIn').value === expected",
                arg=payload_str,
            )
            page.click("#doImport")
            page.wait_for_function('() => !document.querySelector("#dlgImport").open')
            self.assertEqual(
                page.evaluate("() => window.amap.core.L.rooms.map((r) => r.id)"),
                ["studio"],
            )
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_chrome56_file_import_filereader_errors_show_toast(self):
        for event_name, delete_after_load in (
            ("onerror", False),
            ("onabort", False),
            ("onerror", True),
            ("onabort", True),
        ):
            init_script = """
                delete Blob.prototype.text;
                delete File.prototype.text;
            """
            context, page, errors = self._new_page(init_script=init_script)
            try:
                page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")
                page.evaluate(
                    """([evtName, deleteAfter]) => {
                        if (deleteAfter) {
                            delete Blob.prototype.text;
                            delete File.prototype.text;
                        }
                        FileReader.prototype.readAsText = function() {
                            var self = this;
                            setTimeout(function() {
                                if (typeof self[evtName] === "function") {
                                    self[evtName](new Event(evtName.slice(2)));
                                }
                            }, 0);
                        };
                        document.querySelector("#dlgImport").showModal();
                    }""",
                    [event_name, delete_after_load],
                )
                page.set_input_files(
                    "#fileIn",
                    {"name": "broken.json", "mimeType": "application/json", "buffer": b"{}"},
                )
                page.wait_for_function(
                    '() => document.querySelector("#toast").classList.contains("bad") && '
                    'document.querySelector("#toast").textContent.toLowerCase().indexOf("failed to read") !== -1'
                )
                self.assertEqual(page.evaluate("() => document.querySelector('#fileIn').value"), "")
                self.assertEqual(errors, [], f"unexpected pageerror for {event_name} (delete_after={delete_after_load})")
            finally:
                context.close()

    def test_map_es56_html_chrome56_polyfills_strict_es5(self):
        with open(MAP_HTML, "r", encoding="utf-8") as f:
            html = f.read()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I)
        self.assertTrue(scripts, "Expected at least one inline <script> in deck/map_es56.html")
        combined = "\n".join(scripts)
        self.assertIn("Blob.prototype.text", combined)

        # Syntax check every inline script with node --check
        for idx, script in enumerate(scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script)
                tmp_js = tf.name
            try:
                proc = subprocess.run(["node", "--check", tmp_js], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"map_es56.html script[{idx}] failed node --check: {proc.stderr}")
            finally:
                os.unlink(tmp_js)

        # Strip comments and string literals to verify strict ES5 in map_es56.html scripts
        code_only = []
        i = 0
        n = len(combined)
        while i < n:
            ch = combined[i]
            nxt = combined[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                i += 2
                while i < n and combined[i] != "\n":
                    i += 1
            elif ch == "/" and nxt == "*":
                i += 2
                while i + 1 < n and not (combined[i] == "*" and combined[i + 1] == "/"):
                    i += 1
                i += 2
            elif ch in ("'", '"'):
                quote = ch
                i += 1
                while i < n:
                    if combined[i] == "\\":
                        i += 2
                        continue
                    if combined[i] == quote:
                        i += 1
                        break
                    i += 1
            else:
                code_only.append(ch)
                i += 1
        scanned = "".join(code_only)
        self.assertIsNone(re.search(r"\b(?:let|const)\b", scanned), "map_es56.html scripts must remain strict ES5 (no let/const)")
        self.assertNotIn("=>", scanned, "map_es56.html scripts must remain strict ES5 (no arrow functions)")
        self.assertNotIn("`", scanned, "map_es56.html scripts must remain strict ES5 (no template literals)")
        self.assertIsNone(re.search(r"\?\.", scanned), "Optional chaining (?.) is not supported in Chrome 56")
        self.assertIsNone(re.search(r"\?\?", scanned), "Nullish coalescing (??) is not supported in Chrome 56")


if __name__ == "__main__":
    unittest.main()
