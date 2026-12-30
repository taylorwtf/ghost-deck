"""Regression tests for ES5 localStorage guards across deck/index.html, deck/map_es56.html, and deck/amap_es56.js."""

import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
MAP_HTML = os.path.join(DECK_DIR, "map_es56.html")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")


def _run_node_json(script, *args):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node, "-e", script, *args],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    out = proc.stdout.strip()
    return json.loads(out) if out else None


class TestFrontendLocalStorageGuards(unittest.TestCase):
    def test_static_zero_unguarded_localstorage_and_chrome56_syntax(self):
        acorn_bin = shutil.which("acorn")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        # 1. node --check on deck/amap_es56.js
        chk = subprocess.run(
            [node, "--check", AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(chk.returncode, 0, f"node --check failed on amap_es56.js: {chk.stderr}")

        # 2. Extract scripts and verify Chrome 56 / ES5 syntax + zero unguarded localStorage AST nodes
        # Resolve acorn module path if installed globally or alongside the acorn binary
        acorn_dir = ""
        if acorn_bin:
            real_bin = os.path.realpath(acorn_bin)
            acorn_dir = os.path.dirname(os.path.dirname(real_bin))

        js_audit = r"""
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const indexHtml = fs.readFileSync(process.argv[1], "utf8");
const mapHtml = fs.readFileSync(process.argv[2], "utf8");
const amapJs = fs.readFileSync(process.argv[3], "utf8");
const acornDir = process.argv[4];

let acorn = null;
if (acornDir) {
  try {
    acorn = require(acornDir);
  } catch (e) {
    acorn = null;
  }
}
if (!acorn) {
  try {
    acorn = require("acorn");
  } catch (e) {
    acorn = null;
  }
}
assert(acorn, "acorn parser is required for AST localStorage guard audit");

function extractInlineScripts(html) {
  const scripts = [];
  const re = /<script\b[^>]*>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(html)) !== null) {
    const body = m[1];
    if (body && body.trim()) {
      const lineOffset = html.slice(0, m.index).split("\n").length - 1;
      scripts.push({ code: body, lineOffset });
    }
  }
  return scripts;
}

function findUnguardedLocalStorage(ast, fileLabel, lineOffset) {
  const unguarded = [];
  let totalCalls = 0;

  function walk(node, inTryBlock) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i++) walk(node[i], inTryBlock);
      return;
    }
    if (node.type === "TryStatement") {
      walk(node.block, true);
      if (node.handler) walk(node.handler, inTryBlock);
      if (node.finalizer) walk(node.finalizer, inTryBlock);
      return;
    }
    if (
      node.type === "MemberExpression" &&
      node.object &&
      node.object.type === "Identifier" &&
      node.object.name === "localStorage"
    ) {
      totalCalls++;
      if (!inTryBlock) {
        const line = node.loc ? node.loc.start.line + lineOffset : 0;
        const prop = node.property && node.property.name ? node.property.name : "?";
        unguarded.push(`${fileLabel}:${line} localStorage.${prop}`);
      }
    }
    for (const k of Object.keys(node)) {
      if (k === "loc" || k === "start" || k === "end" || k === "type") continue;
      walk(node[k], inTryBlock);
    }
  }

  walk(ast, false);
  return { totalCalls, unguarded };
}

const report = {
  files: {},
  unguarded: [],
};

// deck/index.html inline scripts MUST parse as strict ES5
let indexTotal = 0;
for (const s of extractInlineScripts(indexHtml)) {
  const ast = acorn.parse(s.code, { ecmaVersion: 5, locations: true });
  const r = findUnguardedLocalStorage(ast, "deck/index.html", s.lineOffset);
  indexTotal += r.totalCalls;
  report.unguarded.push(...r.unguarded);
}
report.files["deck/index.html"] = indexTotal;

// deck/map_es56.html inline scripts MUST parse as strict ES5
let mapTotal = 0;
for (const s of extractInlineScripts(mapHtml)) {
  const ast = acorn.parse(s.code, { ecmaVersion: 5, locations: true });
  const r = findUnguardedLocalStorage(ast, "deck/map_es56.html", s.lineOffset);
  mapTotal += r.totalCalls;
  report.unguarded.push(...r.unguarded);
}
report.files["deck/map_es56.html"] = mapTotal;

// deck/amap_es56.js MUST parse as Chrome 56 compatible ES2017 (no ?., ??, object spread)
const amapAst = acorn.parse(amapJs, { ecmaVersion: 2017, locations: true });
const amapRes = findUnguardedLocalStorage(amapAst, "deck/amap_es56.js", 0);
report.files["deck/amap_es56.js"] = amapRes.totalCalls;
report.unguarded.push(...amapRes.unguarded);

// Verify safeStorageGet, safeStorageSet, safeStorageRemove exist and parse as strict ES5
const helperStart = amapJs.indexOf("function safeStorageGet(");
const helperEnd = amapJs.indexOf("function readFileText(", helperStart);
assert(helperStart >= 0 && helperEnd > helperStart, "safeStorage helpers not found near readFileText");
const helperBlock = amapJs.slice(helperStart, helperEnd);
acorn.parse(helperBlock, { ecmaVersion: 5 });
assert(helperBlock.includes("function safeStorageGet("));
assert(helperBlock.includes("function safeStorageSet("));
assert(helperBlock.includes("function safeStorageRemove("));

console.log(JSON.stringify(report));
"""
        res = _run_node_json(js_audit, INDEX_HTML, MAP_HTML, AMAP_JS, acorn_dir)
        self.assertEqual(
            res["unguarded"],
            [],
            f"Found unguarded localStorage calls: {res['unguarded']}",
        )
        self.assertGreaterEqual(res["files"]["deck/index.html"], 9)
        self.assertGreaterEqual(res["files"]["deck/map_es56.html"], 2)
        self.assertGreaterEqual(res["files"]["deck/amap_es56.js"], 15)

    def test_map_es56_bootstrap_survives_throwing_localstorage(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
assert(m, "Could not locate <script> in map_es56.html");
const scriptSrc = m[1];

for (const errName of ["SecurityError", "QuotaExceededError"]) {
  const fetchCalls = [];
  const throwingStorage = {
    getItem: () => { const e = new Error(errName); e.name = errName; throw e; },
    setItem: () => { const e = new Error(errName); e.name = errName; throw e; },
    removeItem: () => { const e = new Error(errName); e.name = errName; throw e; },
  };
  const doc = {
    body: { appendChild: () => {} },
    getElementById: () => null,
    querySelector: () => null,
    createElement: () => ({ style: {}, textContent: "" }),
  };
  const sandbox = {
    document: doc,
    location: { origin: "http://192.168.0.111:8400", search: "?kiosk=1", reload: () => {} },
    sessionStorage: throwingStorage,
    localStorage: throwingStorage,
    Headers,
    Blob,
    URL: { createObjectURL: () => "blob:test-1" },
    setTimeout: () => 1,
    clearTimeout: () => {},
    fetch: (url, init) => {
      fetchCalls.push({ url, init });
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers(),
        text: () => Promise.resolve("/* map */"),
      });
    },
  };
  sandbox.window = sandbox;

  vm.runInNewContext(scriptSrc, sandbox);
  assert.strictEqual(
    sandbox.window.__AMAP_DEFAULT_ORIGIN,
    "http://192.168.0.111:8400/ham",
    "window.__AMAP_DEFAULT_ORIGIN must be set before loadApartmentMap()"
  );
  assert.strictEqual(fetchCalls.length, 1, "loadApartmentMap() must execute even when localStorage throws " + errName);
  assert.strictEqual(fetchCalls[0].url, "apartment-map.js");
}

console.log(JSON.stringify({ ok: true }));
"""
        res = _run_node_json(js_test, MAP_HTML)
        self.assertTrue(res["ok"])

    def test_amap_voice_init_and_turn_on_survive_throwing_localstorage(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const helperStart = src.indexOf("function safeStorageGet(");
const helperEnd = src.indexOf("function readFileText(", helperStart);
const mcStart = src.indexOf("class MapCore {");
const rbStart = src.indexOf("class RestBridge {");
assert(helperStart >= 0 && helperEnd > helperStart && mcStart > 0 && rbStart > mcStart);
const code =
  src.slice(helperStart, helperEnd) +
  "\n" +
  src.slice(mcStart, rbStart) +
  "\nmodule.exports = { MapCore, safeStorageGet, safeStorageSet, safeStorageRemove };";

function makeThrowingStorage(errName) {
  const boom = () => {
    const e = new Error(errName);
    e.name = errName;
    throw e;
  };
  return { getItem: boom, setItem: boom, removeItem: boom };
}

(async () => {
  // 1. Throwing localStorage during voiceInit() and turnOn()
  for (const errName of ["SecurityError", "QuotaExceededError"]) {
    const sandbox = {
      localStorage: makeThrowingStorage(errName),
      document: {
        hidden: false,
        createElement: (tag) => ({ tagName: tag.toUpperCase(), src: "", alt: "" }),
      },
      safeImageUrl: (u) => (typeof u === "string" && u.startsWith("http") ? u : null),
      setTimeout: () => 1,
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const { MapCore, safeStorageGet, safeStorageSet, safeStorageRemove } = sandbox.module.exports;

    assert.strictEqual(safeStorageGet("k"), null);
    assert.strictEqual(safeStorageSet("k", "v"), false);
    assert.strictEqual(safeStorageRemove("k"), false);

    const hico = { textContent: "", children: [], appendChild(el) { this.children.push(el); } };
    const bHermes = { querySelector: () => hico };
    const voiceStates = [];
    const core = Object.create(MapCore.prototype);
    core._destroyed = false;
    core.el = (sel) => (sel === "#bHermes" ? bHermes : null);
    core.voiceState = (btn, st) => voiceStates.push(st);
    core.voiceInit();

    assert.strictEqual(core.voiceUrl, "");
    assert.strictEqual(hico.textContent, "\u25C7");
    assert.strictEqual(hico.children.length, 0);
    assert.deepStrictEqual(voiceStates, ["offline"]);

    // turnOn() must not throw when localStorage.getItem("amap_bmode") throws
    const calls = [];
    core.canDim = () => true;
    core.canTemp = () => false;
    core.canColor = () => false;
    core.call = (svc, data) => { calls.push({ svc, data }); return Promise.resolve(true); };
    await core.turnOn("light.kitchen_ki1", 50);
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(calls[0].svc, "turn_on");
    assert.strictEqual(calls[0].data.transition, undefined);
  }

  // 2. Working localStorage still preserves amap_voice, amap_icon, and amap_bmode
  {
    const store = {
      amap_voice: "http://127.0.0.1:8321",
      amap_icon: "https://example.com/icon.png",
      amap_bmode: "transition",
    };
    const sandbox = {
      localStorage: {
        getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
        setItem: (k, v) => { store[k] = String(v); },
        removeItem: (k) => { delete store[k]; },
      },
      document: {
        hidden: false,
        createElement: (tag) => ({ tagName: tag.toUpperCase(), src: "", alt: "" }),
        addEventListener: () => {},
      },
      safeImageUrl: (u) => (typeof u === "string" && u.startsWith("http") ? u : null),
      setTimeout: () => 1,
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const { MapCore } = sandbox.module.exports;

    const hico = { textContent: "", children: [], appendChild(el) { this.children.push(el); } };
    const bHermes = { querySelector: () => hico };
    const core = Object.create(MapCore.prototype);
    core._destroyed = false;
    core.el = (sel) => (sel === "#bHermes" ? bHermes : null);
    core.voiceState = () => {};
    core.voicePoll = () => {};
    core.voiceInit();

    assert.strictEqual(core.voiceUrl, "http://127.0.0.1:8321");
    assert.strictEqual(hico.children.length, 1);
    assert.strictEqual(hico.children[0].src, "https://example.com/icon.png");

    const calls = [];
    core.canDim = () => true;
    core.canTemp = () => false;
    core.canColor = () => false;
    core.call = (svc, data) => { calls.push({ svc, data }); return Promise.resolve(true); };
    await core.turnOn("light.kitchen_ki1", 50);
    assert.strictEqual(calls[0].data.transition, 0.4);
  }

  console.log(JSON.stringify({ ok: true }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        res = _run_node_json(js_test, AMAP_JS)
        self.assertTrue(res["ok"])

    def test_rest_bridge_survives_throwing_localstorage_and_preserves_save_rejection(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const helperStart = src.indexOf("function safeStorageGet(");
const helperEnd = src.indexOf("function readFileText(", helperStart);
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
assert(helperStart >= 0 && helperEnd > helperStart && rbStart > 0 && hbStart > rbStart);
const code =
  src.slice(helperStart, helperEnd) +
  "\n" +
  src.slice(rbStart, hbStart) +
  "\nmodule.exports = RestBridge;";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeThrowingStorage(errName) {
  const boom = () => {
    const e = new Error(errName);
    e.name = errName;
    throw e;
  };
  return { getItem: boom, setItem: boom, removeItem: boom };
}

(async () => {
  // 1. Throwing localStorage with window.__AMAP_DEFAULT_ORIGIN set -> proxy routing works!
  {
    const fetchCalls = [];
    const sandbox = {
      localStorage: makeThrowingStorage("SecurityError"),
      window: { __AMAP_DEFAULT_ORIGIN: "http://127.0.0.1:8400/ham" },
      document: { hidden: false, addEventListener: () => {} },
      location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
      URLSearchParams,
      DEFAULT: { meta: { planRev: 1 }, rooms: [], lights: [] },
      validateLayout: () => true,
      fetch: (url, init) => {
        fetchCalls.push({ url, init });
        if (String(url).endsWith("amap.session")) {
          return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("tok-123") });
        }
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: { get: () => null },
          json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
        });
      },
      WebSocket: class {},
      setTimeout: () => 1,
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const RestBridge = sandbox.module.exports;

    let voiceInitCalls = 0;
    let paintCalls = 0;
    const core = {
      states: {},
      L: { rooms: [{ id: "r1" }], lights: [] },
      setBridge: () => {},
      setConn: () => {},
      setStates: (m) => { core.states = m; },
      paint: () => { paintCalls++; },
      toast: () => {},
      voiceInit: () => { voiceInitCalls++; },
    };

    const bridge = new RestBridge(core);
    await flushMicrotasks();

    assert.strictEqual(bridge.base, "http://127.0.0.1:8400/ham");
    assert.strictEqual(bridge.isProxyBase(), true);
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(bridge.connected, true);
    assert.ok(fetchCalls.some((c) => c.url === "http://127.0.0.1:8400/ham/api/states?scope=map"));

    // stamp() must not throw
    bridge.stamp();

    // settings() must return safe defaults
    const s = bridge.settings();
    assert.strictEqual(s.token, "");
    assert.strictEqual(s.origin, "");
    assert.strictEqual(s.voiceUrl, "");
    assert.strictEqual(s.bmode, "instant");

    // autoAuth() must not fail when setItem throws
    bridge.autoAuth();
    await flushMicrotasks();
    assert.strictEqual(bridge.token, "tok-123");

    // applySettings() must not throw and must update base/token/voiceInit
    bridge.applySettings({
      token: "direct-tok",
      origin: "http://ha.local:8123/",
      voiceUrl: "http://127.0.0.1:8321",
      bmode: "transition",
    });
    await flushMicrotasks();
    assert.strictEqual(bridge.base, "http://ha.local:8123");
    assert.strictEqual(bridge.token, "direct-tok");
    assert.strictEqual(voiceInitCalls, 1);

    // pullLayout() must not throw when localStorage throws
    bridge.connected = true;
    bridge._layoutPulled = false;
    bridge._pullingLayout = false;
    const remoteLayout = { meta: { planRev: 1 }, rooms: [{ id: "remote-r1" }], lights: [] };
    const cardContent = JSON.stringify({
      __kind: RestBridge.STORE_MARK,
      at: new Date().toISOString(),
      layout: remoteLayout,
    });
    bridge.callWS = () => Promise.resolve({
      views: [{ cards: [{ type: "markdown", content: cardContent }] }],
    });
    await bridge.pullLayout();
    assert.strictEqual(JSON.stringify(core.L), JSON.stringify(remoteLayout));
    assert.ok(paintCalls >= 1);

    // saveLayout() MUST still reject on localStorage.setItem error so callers show error toast
    let rejectedErr = null;
    try {
      await bridge.saveLayout(core.L);
    } catch (e) {
      rejectedErr = e;
    }
    assert.ok(rejectedErr && rejectedErr.name === "SecurityError", "saveLayout must still reject on storage write error");
  }

  // 2. Without window.__AMAP_DEFAULT_ORIGIN, RestBridge.init falls back to location.origin
  {
    const sandbox = {
      localStorage: makeThrowingStorage("QuotaExceededError"),
      window: {},
      document: { hidden: false, addEventListener: () => {} },
      location: { origin: "http://ha.local:8123", search: "" },
      URLSearchParams,
      fetch: () => Promise.resolve({ ok: false, status: 502, headers: { get: () => null } }),
      WebSocket: class {},
      setTimeout: () => 1,
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const RestBridge = sandbox.module.exports;
    const core = {
      states: {},
      L: { rooms: [], lights: [] },
      setBridge: () => {},
      setConn: () => {},
      setStates: () => {},
      paint: () => {},
      toast: () => {},
    };
    const bridge = new RestBridge(core);
    assert.strictEqual(bridge.base, "http://ha.local:8123");
    assert.strictEqual(bridge.isProxyBase(), false);
  }

  // 3. Normal persistence unchanged when localStorage works
  {
    const store = {};
    const sandbox = {
      localStorage: {
        getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
        setItem: (k, v) => { store[k] = String(v); },
        removeItem: (k) => { delete store[k]; },
      },
      window: { __AMAP_DEFAULT_ORIGIN: "http://127.0.0.1:8400/ham" },
      document: { hidden: false, addEventListener: () => {} },
      location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
      URLSearchParams,
      fetch: () => Promise.resolve({ ok: false, status: 502, headers: { get: () => null } }),
      WebSocket: class {},
      setTimeout: () => 1,
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const RestBridge = sandbox.module.exports;
    const core = {
      states: {},
      L: { rooms: [], lights: [] },
      setBridge: () => {},
      setConn: () => {},
      setStates: () => {},
      paint: () => {},
      toast: () => {},
      voiceInit: () => {},
    };
    const bridge = new RestBridge(core);
    bridge.applySettings({
      token: "saved-tok",
      origin: "http://ha.local:8123",
      voiceUrl: "http://127.0.0.1:8321/",
      bmode: "transition",
    });
    assert.strictEqual(store.amap_token, "saved-tok");
    assert.strictEqual(store.amap_origin, "http://ha.local:8123");
    assert.strictEqual(store.amap_voice, "http://127.0.0.1:8321");
    assert.strictEqual(store.amap_bmode, "transition");
    const s = bridge.settings();
    assert.strictEqual(s.token, "saved-tok");
    assert.strictEqual(s.origin, "http://ha.local:8123");
    assert.strictEqual(s.voiceUrl, "http://127.0.0.1:8321");
    assert.strictEqual(s.bmode, "transition");
    bridge.stamp();
    assert.ok(parseInt(store.amap_layout_at, 10) > 0);
  }

  console.log(JSON.stringify({ ok: true }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        res = _run_node_json(js_test, AMAP_JS)
        self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main()
