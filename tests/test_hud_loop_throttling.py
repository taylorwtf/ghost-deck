#!/usr/bin/env python3
"""Regression tests for HUD canvas loop throttling, visibility guards, and peak caching."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const html = fs.readFileSync(process.argv[1], "utf8");
const scripts = [];
const re = /<script[^>]*>([\s\S]*?)<\/script>/gi;
let m;
while ((m = re.exec(html)) !== null) {
  if (m[1].trim()) scripts.push(m[1]);
}
const appScript = scripts.join("\n;\n");

// Track metrics
const metrics = {
  hudDraws: 0,
  opDraws: 0,
  mathExpCalls: 0,
  peakSortCalls: 0,
  hudHotStrokeSeen: false,
  wfHotFillSeen: false,
  opBioUpdates: 0,
  opLastStateText: "",
};

// Mock Canvas 2D Context
function makeCtx(canvasId) {
  let _fillStyle = "";
  let _strokeStyle = "";
  return {
    get fillStyle() { return _fillStyle; },
    set fillStyle(v) {
      _fillStyle = v;
      if (canvasId === "hudWf" && typeof v === "string" && v.indexOf("226,27,121") >= 0) {
        metrics.wfHotFillSeen = true;
      }
    },
    get strokeStyle() { return _strokeStyle; },
    set strokeStyle(v) {
      _strokeStyle = v;
      if (canvasId === "hudScopeC" && v === "#e21b79") {
        metrics.hudHotStrokeSeen = true;
      }
    },
    lineWidth: 1,
    font: "",
    globalAlpha: 1,
    fillRect(x, y, w, h) {
      if (canvasId === "hudScopeC" && x === 0 && y === 0 && w === 1818 && h === 332) {
        metrics.hudDraws++;
      }
    },
    clearRect() {
      if (canvasId === "opCanvas") {
        metrics.opDraws++;
      }
    },
    strokeRect() {},
    beginPath() {},
    closePath() {},
    moveTo() {},
    lineTo() {},
    arc() {},
    stroke() {},
    fill() {},
    fillText() {},
    save() {},
    restore() {},
    rect() {},
    clip() {},
    drawImage() {},
  };
}

// Mock DOM elements
const elements = {};
function makeEl(id, tag) {
  let _text = "";
  const el = {
    id: id || "",
    tagName: (tag || "DIV").toUpperCase(),
    width: id === "opCanvas" ? 260 : 1818,
    height: id === "opCanvas" ? 260 : 404,
    style: {},
    className: "",
    value: "",
    innerHTML: "",
    childNodes: [],
    options: [],
    selectedIndex: 0,
    classList: {
      toggle() {},
      add() {},
      remove() {},
    },
    get textContent() { return _text; },
    set textContent(v) {
      _text = String(v);
      if (id === "opState") {
        metrics.opBioUpdates++;
        metrics.opLastStateText = _text;
      }
    },
    getContext() {
      return makeCtx(id || "hudWf");
    },
    getAttribute(k) { return this._attrs ? this._attrs[k] || null : null; },
    setAttribute(k, v) { this._attrs = this._attrs || {}; this._attrs[k] = String(v); },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 1818, height: 404 }; },
    click() {},
    focus() {},
    pause() {},
    play() {},
    load() {},
    appendChild() {},
    removeChild() {},
  };
  return el;
}

const docListeners = {};
let docHidden = false;

const documentMock = {
  get hidden() { return docHidden; },
  body: makeEl("body", "BODY"),
  activeElement: null,
  getElementById(id) {
    if (!elements[id]) elements[id] = makeEl(id, id.endsWith("C") || id === "opCanvas" ? "CANVAS" : "DIV");
    return elements[id];
  },
  createElement(tag) {
    return makeEl(tag === "canvas" ? "hudWf" : "", tag);
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn) {
    if (!docListeners[ev]) docListeners[ev] = [];
    docListeners[ev].push(fn);
  },
  dispatchEvent(ev) {
    const fns = docListeners[ev.type] || [];
    for (let i = 0; i < fns.length; i++) fns[i](ev);
  },
};

// Deterministic rAF queue
let nextRafId = 1;
const rafQueue = new Map();
function requestAnimationFrameMock(cb) {
  const id = nextRafId++;
  rafQueue.set(id, cb);
  return id;
}
function cancelAnimationFrameMock(id) {
  rafQueue.delete(id);
}
function pendingHudOpRafs() {
  let n = 0;
  for (const cb of rafQueue.values()) {
    if (cb && (cb.name === "hudScopeLoop" || cb.name === "drawOpRig")) n++;
  }
  return n;
}
function stepRaf(ts) {
  const batch = Array.from(rafQueue.entries());
  rafQueue.clear();
  for (const [id, cb] of batch) {
    cb(ts);
  }
}

// Wrap Math.exp and Array.prototype.sort inside sandbox
const origExp = Math.exp;
const mathProxy = Object.create(Math);
mathProxy.exp = function(v) {
  metrics.mathExpCalls++;
  return origExp(v);
};

const sandbox = {
  console,
  Math: mathProxy,
  document: documentMock,
  location: { protocol: "http:", host: "127.0.0.1:8400", search: "", pathname: "/" },
  navigator: { userAgent: "Chrome/56" },
  localStorage: {
    _d: {},
    getItem(k) { return this._d[k] || null; },
    setItem(k, v) { this._d[k] = String(v); },
  },
  requestAnimationFrame: requestAnimationFrameMock,
  cancelAnimationFrame: cancelAnimationFrameMock,
  addEventListener: () => {},
  removeEventListener: () => {},
  innerWidth: 1920,
  innerHeight: 1080,
  devicePixelRatio: 1,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
  WebSocket: function() {},
  Image: function() {},
  Event: function(type) { this.type = type; },
};
sandbox.window = sandbox;
sandbox.self = sandbox;

const ctx = vm.createContext(sandbox);

// Instrument Array.prototype.sort in the VM realm to detect peak sorting during hudScopeLoop
vm.runInContext(`
  var _origSort = Array.prototype.sort;
  Array.prototype.sort = function(cmp) {
    if (this.length > 0 && this[0] && this[0].c && typeof this[0].sig === "number") {
      __onPeakSort();
    }
    return _origSort.apply(this, arguments);
  };
`, ctx);
sandbox.__onPeakSort = function() { metrics.peakSortCalls++; };

vm.runInContext(appScript, ctx);

// Ensure VIEW starts as "hud" and feed sample emitters via updateHudScope
const sampleCons = [
  { key: "W:aa:11", skey: "w:aa:11", id: "ALPHA_AP", mhz: 2437, sig: -48, type: "WIFI BSS" },
  { key: "W:bb:22", skey: "w:bb:22", id: "BRAVO_AP", mhz: 5180, sig: -62, type: "WIFI BSS" },
  { key: "C:101",   skey: "c:101",   id: "PCI 101",  mhz: 750,  sig: -75, type: "LTE CELL" },
];

sandbox.setView("hud");
metrics.mathExpCalls = 0;
metrics.peakSortCalls = 0;
sandbox.updateHudScope(sampleCons);

const updateExpCalls = metrics.mathExpCalls;
const updateSortCalls = metrics.peakSortCalls;

// 1. Run 60 frames at 16.67ms intervals (~1000ms) on visible HUD
metrics.hudDraws = 0;
metrics.opDraws = 0;
metrics.mathExpCalls = 0;
metrics.peakSortCalls = 0;
metrics.opBioUpdates = 0;

let ts = 1000;
for (let f = 0; f < 60; f++) {
  stepRaf(ts);
  ts += 16.67;
}
const hudVisibleRes = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  mathExpCalls: metrics.mathExpCalls,
  peakSortCalls: metrics.peakSortCalls,
  opBioUpdates: metrics.opBioUpdates,
  pendingRafs: pendingHudOpRafs(),
};

// 2. Verify dynamic WATCH / HUD_HOVER highlighting without calling updateHudScope
metrics.hudHotStrokeSeen = false;
metrics.wfHotFillSeen = false;
sandbox.HUD_HOVER = "w:aa:11";
ts += 120;
stepRaf(ts);
const hoverRes = {
  hudHotStrokeSeen: metrics.hudHotStrokeSeen,
  wfHotFillSeen: metrics.wfHotFillSeen,
};
sandbox.HUD_HOVER = null;

// 3. Switch to wifi tab: queued rAF must exit with 0 draws and schedule 0 further rAFs
sandbox.setView("wifi");
metrics.hudDraws = 0;
metrics.opDraws = 0;
for (let f = 0; f < 10; f++) {
  ts += 120;
  stepRaf(ts);
}
const wifiRes = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  pendingRafs: pendingHudOpRafs(),
};

// 4. Switch back to HUD: must restart and draw immediately on first frame
sandbox.setView("hud");
metrics.hudDraws = 0;
metrics.opDraws = 0;
ts += 16.67;
stepRaf(ts);
const returnHudImmediate = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  pendingRafs: pendingHudOpRafs(),
};

// 5. Hide document via visibilitychange: must stop both loops with 0 draws and 0 pending rAFs
docHidden = true;
documentMock.dispatchEvent({ type: "visibilitychange" });
metrics.hudDraws = 0;
metrics.opDraws = 0;
for (let f = 0; f < 10; f++) {
  ts += 120;
  stepRaf(ts);
}
const hiddenEventRes = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  pendingRafs: pendingHudOpRafs(),
};

// 6. Restore visibility via visibilitychange: must restart and draw immediately
docHidden = false;
documentMock.dispatchEvent({ type: "visibilitychange" });
metrics.hudDraws = 0;
metrics.opDraws = 0;
ts += 16.67;
stepRaf(ts);
const visibleRestartRes = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  pendingRafs: pendingHudOpRafs(),
};

// 7. Hide document WITHOUT visibilitychange (simulates queued rAF arriving after backgrounding)
docHidden = true;
metrics.hudDraws = 0;
metrics.opDraws = 0;
ts += 120;
stepRaf(ts);
const hiddenQueuedRafRes = {
  hudDraws: metrics.hudDraws,
  opDraws: metrics.opDraws,
  pendingRafs: pendingHudOpRafs(),
};

// 8. Restore visibility and test missing/zero ts direct call + subsequent rAF
docHidden = false;
documentMock.dispatchEvent({ type: "visibilitychange" });
metrics.hudDraws = 0;
sandbox.hudScopeLoop(0);
const zeroTsDraws = metrics.hudDraws;
// Subsequent monotonic rAF timestamp must not stall even after Date.now() fallback
ts += 120;
stepRaf(ts);
const afterZeroTsDraws = metrics.hudDraws;

// 9. Verify alertPulse elapsed-time decay at 10fps (~0.9/s => after 1.5s pulse should decay to 0)
sandbox._opPulse(1.0);
for (let f = 0; f < 15; f++) {
  ts += 100;
  stepRaf(ts);
}
const bioAfterDecay = metrics.opLastStateText;

console.log(JSON.stringify({
  updateExpCalls,
  updateSortCalls,
  hudVisibleRes,
  hoverRes,
  wifiRes,
  returnHudImmediate,
  hiddenEventRes,
  visibleRestartRes,
  hiddenQueuedRafRes,
  zeroTsDraws,
  afterZeroTsDraws,
  bioAfterDecay,
}));
"""


class TestHudLoopThrottling(unittest.TestCase):
    def test_hud_throttling_visibility_and_peak_caching(self):
        proc = subprocess.run(
            ["node", "-e", NODE_HARNESS, INDEX_HTML],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
        )
        res = json.loads(proc.stdout.strip().splitlines()[-1])

        # Peak caching: Math.exp and peak sorting run on updateHudScope, NEVER on hudScopeLoop frames
        self.assertGreater(res["updateExpCalls"], 0)
        self.assertEqual(res["updateSortCalls"], 1)
        self.assertEqual(res["hudVisibleRes"]["mathExpCalls"], 0)
        self.assertEqual(res["hudVisibleRes"]["peakSortCalls"], 0)

        # Throttled cadence on HUD: 10 fps (9..15 draws over 1 second of 60Hz ticks)
        self.assertGreaterEqual(res["hudVisibleRes"]["hudDraws"], 9)
        self.assertLessEqual(res["hudVisibleRes"]["hudDraws"], 15)
        self.assertGreaterEqual(res["hudVisibleRes"]["opDraws"], 9)
        self.assertLessEqual(res["hudVisibleRes"]["opDraws"], 15)
        self.assertGreaterEqual(res["hudVisibleRes"]["opBioUpdates"], 3)
        self.assertLessEqual(res["hudVisibleRes"]["opBioUpdates"], 6)

        # Hover highlight updates dynamically at draw time without updateHudScope
        self.assertTrue(res["hoverRes"]["hudHotStrokeSeen"])
        self.assertTrue(res["hoverRes"]["wfHotFillSeen"])

        # Hidden tab (VIEW === "wifi"): zero draws and zero pending rAFs
        self.assertEqual(res["wifiRes"]["hudDraws"], 0)
        self.assertEqual(res["wifiRes"]["opDraws"], 0)
        self.assertEqual(res["wifiRes"]["pendingRafs"], 0)

        # Returning to HUD restarts both loops and draws immediately on first frame
        self.assertEqual(res["returnHudImmediate"]["hudDraws"], 1)
        self.assertEqual(res["returnHudImmediate"]["opDraws"], 1)
        self.assertEqual(res["returnHudImmediate"]["pendingRafs"], 2)

        # document.hidden via visibilitychange stops both loops completely
        self.assertEqual(res["hiddenEventRes"]["hudDraws"], 0)
        self.assertEqual(res["hiddenEventRes"]["opDraws"], 0)
        self.assertEqual(res["hiddenEventRes"]["pendingRafs"], 0)

        # Restoring visibility restarts both loops and draws immediately
        self.assertEqual(res["visibleRestartRes"]["hudDraws"], 1)
        self.assertEqual(res["visibleRestartRes"]["opDraws"], 1)
        self.assertEqual(res["visibleRestartRes"]["pendingRafs"], 2)

        # Queued rAF arriving after document.hidden=true exits with 0 draws and 0 re-schedules
        self.assertEqual(res["hiddenQueuedRafRes"]["hudDraws"], 0)
        self.assertEqual(res["hiddenQueuedRafRes"]["opDraws"], 0)
        self.assertEqual(res["hiddenQueuedRafRes"]["pendingRafs"], 0)

        # Missing/zero ts fallback does not throw or stall subsequent rAF frames
        self.assertEqual(res["zeroTsDraws"], 1)
        self.assertGreater(res["afterZeroTsDraws"], 1)

        # alertPulse decays by elapsed time (after 1.5s, no longer ANOMALY LOCK)
        self.assertNotEqual(res["bioAfterDecay"], "ANOMALY LOCK")

    def test_es5_syntax_in_modified_hud_and_op_regions(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        # Extract from updateHudScope through hudScopeLoop and the operator IIFE
        m_hud = re.search(r"var HUD_FRAME_MS=[\s\S]*?if\(VIEW===\"hud\"&&!document\.hidden\)HUD_RAF=", html)
        m_op = re.search(r"var OP_RAF=0[\s\S]*?window\._startOpRig\(\);", html)
        self.assertIsNotNone(m_hud, "Could not locate HUD loop block")
        self.assertIsNotNone(m_op, "Could not locate operator rig block")
        for label, snippet in [("hud", m_hud.group(0)), ("op", m_op.group(0))]:
            self.assertNotRegex(snippet, r"\b(let|const)\b", f"ES6 declaration in {label}")
            self.assertNotIn("=>", snippet, f"Arrow function in {label}")
            self.assertNotIn("`", snippet, f"Template literal in {label}")


if __name__ == "__main__":
    unittest.main()
