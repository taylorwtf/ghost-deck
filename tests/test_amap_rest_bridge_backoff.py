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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class TestAmapRestBridgeBackoff(unittest.TestCase):
    def test_chrome56_compatibility_and_no_sim_mode(self):
        node = shutil.which("node")
        if node:
            proc = subprocess.run(
                [node, "--check", AMAP_JS],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        # RestBridge block must be Chrome 56 compatible and free of setInterval / .finally / AbortController
        rb_start = src.index("class RestBridge {")
        rb_end = src.index("class HassBridge {", rb_start)
        rb_block = src[rb_start:rb_end]
        self.assertNotIn(".finally(", rb_block)
        self.assertNotIn("AbortController", rb_block)
        self.assertNotIn("setInterval(", rb_block)
        self.assertNotIn(".sim", rb_block)

        # MapCore._svc must have no sim fabrication
        svc_start = src.index("async _svc(svc, data) {")
        svc_end = src.index("normalizePct(pct) {", svc_start)
        svc_block = src[svc_start:svc_end]
        self.assertNotIn(".sim", svc_block)
        self.assertNotIn(".finally(", svc_block)

        # Entire file must not contain optional chaining (?.) or nullish coalescing (??)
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

    def test_boot_outage_backoff_error_classification_recovery_and_visibility(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const rbStart = src.indexOf("class RestBridge {");
const rbEnd = src.indexOf("class HassBridge {");
assert(rbStart > 0 && rbEnd > rbStart, "Could not locate RestBridge class");
const restBridgeCode = src.slice(rbStart, rbEnd) + "\nmodule.exports = RestBridge;";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({ amap_origin: "http://127.0.0.1:8400/ham" }, opts.store || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };

  const listeners = {};
  const doc = {
    hidden: !!opts.initialHidden,
    addEventListener: (ev, fn) => {
      (listeners[ev] = listeners[ev] || []).push(fn);
    },
  };

  let nextTimerId = 1;
  const timers = new Map();
  const scheduledDelays = [];
  let setIntervalCalls = 0;

  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    scheduledDelays.push(delay);
    return id;
  };
  const clearTimeoutMock = (id) => {
    timers.delete(id);
  };
  const setIntervalMock = () => {
    setIntervalCalls += 1;
    return 9999;
  };

  const fetchCalls = [];
  let fetchHandler = opts.fetchHandler || (() => Promise.reject(new Error("ECONNREFUSED")));
  const fetchMock = (url, init) => {
    fetchCalls.push({ url, init });
    return fetchHandler(url, init);
  };

  const sandbox = {
    localStorage,
    document: doc,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch: fetchMock,
    WebSocket: class {},
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: setIntervalMock,
    clearInterval: () => {},
    module: { exports: null },
  };

  vm.runInNewContext(restBridgeCode, sandbox);
  const RestBridge = sandbox.module.exports;

  const connCalls = [];
  const statesCalls = [];
  const core = {
    states: {},
    setBridge: () => {},
    setConn: (label, warn) => connCalls.push({ label, warn: !!warn }),
    setStates: (m) => {
      core.states = m;
      statesCalls.push(m);
    },
    L: { rooms: [], lights: [] },
    paint: () => {},
    toast: () => {},
  };

  function fireNextTimer() {
    const first = timers.entries().next();
    assert(!first.done, "Expected a pending timer to fire");
    const [id, entry] = first.value;
    timers.delete(id);
    entry.fn();
    return entry.delay;
  }

  return {
    RestBridge,
    core,
    doc,
    listeners,
    timers,
    scheduledDelays,
    getSetIntervalCalls: () => setIntervalCalls,
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    connCalls,
    statesCalls,
    fireNextTimer,
  };
}

(async () => {
  // 1. Boot outage with HTTP 502 -> no sim mode, offline warning chip, visibilitychange already bound, exponential backoff 2s..30s
  const h = makeHarness({
    fetchHandler: () => Promise.resolve({ ok: false, status: 502, headers: makeHeaders({}) }),
  });
  const bridge = new h.RestBridge(h.core);
  let pullLayoutCalls = 0;
  bridge.pullLayout = () => {
    pullLayoutCalls += 1;
    bridge._layoutPulled = true;
  };
  await flushMicrotasks();

  assert.strictEqual(h.getSetIntervalCalls(), 0, "RestBridge must not use setInterval");
  assert.strictEqual("sim" in bridge, false, "RestBridge must not expose sim property");
  assert.strictEqual(bridge.connected, false);
  assert.strictEqual(bridge.failCount, 1);
  assert.strictEqual(bridge.lastErrorStatus, 502);
  assert.strictEqual(h.listeners.visibilitychange.length, 1, "visibilitychange must be registered in init() even on boot outage");
  const lastConn502 = h.connCalls[h.connCalls.length - 1];
  assert.strictEqual(lastConn502.warn, true);
  assert.ok(/offline/i.test(lastConn502.label), "502 should report offline, got: " + lastConn502.label);
  assert.ok(!/auth failed/i.test(lastConn502.label), "502 must not report auth failed");
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000, "1st failure -> 2000ms backoff");

  // 2. HTTP 503 reports missing Home Assistant token and backs off to 4000ms
  h.setFetchHandler(() => Promise.resolve({ ok: false, status: 503, headers: makeHeaders({}) }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.failCount, 2);
  assert.strictEqual(bridge.lastErrorStatus, 503);
  const lastConn503 = h.connCalls[h.connCalls.length - 1];
  assert.strictEqual(lastConn503.warn, true);
  assert.ok(/token/i.test(lastConn503.label), "503 should report missing HA token, got: " + lastConn503.label);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 4000, "2nd failure -> 4000ms backoff");

  // 3. HTTP 401 and 403 report authentication errors and continue backoff 8s, 16s
  h.setFetchHandler(() => Promise.resolve({ ok: false, status: 401, headers: makeHeaders({}) }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.failCount, 3);
  assert.strictEqual(bridge.lastErrorStatus, 401);
  assert.ok(/auth/i.test(h.connCalls[h.connCalls.length - 1].label));
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 8000, "3rd failure -> 8000ms backoff");

  h.setFetchHandler(() => Promise.resolve({ ok: false, status: 403, headers: makeHeaders({}) }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.failCount, 4);
  assert.strictEqual(bridge.lastErrorStatus, 403);
  assert.ok(/auth/i.test(h.connCalls[h.connCalls.length - 1].label));
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 16000, "4th failure -> 16000ms backoff");

  // 4. Network errors cap backoff at 30000ms
  h.setFetchHandler(() => Promise.reject(new Error("ECONNREFUSED")));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.failCount, 5);
  assert.strictEqual(bridge.lastErrorStatus, 0);
  assert.ok(/offline/i.test(h.connCalls[h.connCalls.length - 1].label));
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 30000, "5th failure -> 30000ms cap");

  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.failCount, 6);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 30000, "6th failure stays capped at 30000ms");

  // 5. Boot recovery: HTTP 200 resets backoff, marks connected, sets states, sets live (warn=false), calls pullLayout, schedules 20000ms
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-boot-1"' }),
    json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 200 } }]),
  }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.connected, true);
  assert.strictEqual(bridge.failCount, 0);
  assert.strictEqual(bridge.lastErrorStatus, null);
  assert.strictEqual(bridge._etag, '"etag-boot-1"');
  assert.strictEqual(h.statesCalls.length, 1);
  assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on");
  const liveConn = h.connCalls[h.connCalls.length - 1];
  assert.deepStrictEqual(liveConn, { label: "live", warn: false });
  assert.strictEqual(pullLayoutCalls, 1, "pullLayout must be invoked on initial recovery");
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 20000, "Connected steady-state poll must be 20000ms");

  // 6. Mid-session outage: HTTP 502 clears _etag, marks disconnected, updates warning chip, starts 2s backoff
  h.setFetchHandler(() => Promise.resolve({ ok: false, status: 502, headers: makeHeaders({}) }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(bridge.connected, false);
  assert.strictEqual(bridge._etag, null, "Mid-session failure must clear _etag");
  assert.strictEqual(bridge.failCount, 1);
  assert.strictEqual(bridge.lastErrorStatus, 502);
  assert.strictEqual(h.connCalls[h.connCalls.length - 1].warn, true);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000);

  // 7. Mid-session recovery: fetches without If-None-Match, applies states, restores live, does NOT re-call pullLayout since already succeeded
  const callsBeforeRecover = h.fetchCalls.length;
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-recover-2"' }),
    json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }]),
  }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls[callsBeforeRecover].init.headers["If-None-Match"], undefined, "Recovery fetch must not send stale ETag");
  assert.strictEqual(bridge.connected, true);
  assert.strictEqual(bridge.failCount, 0);
  assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "off");
  assert.deepStrictEqual(h.connCalls[h.connCalls.length - 1], { label: "live", warn: false });
  assert.strictEqual(pullLayoutCalls, 1, "pullLayout must not be re-invoked after it already succeeded");
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 20000);

  // 8. Visibility pause & resume: hidden clears timer and blocks poll; visible polls immediately
  assert.strictEqual(h.timers.size, 1);
  h.doc.hidden = true;
  h.listeners.visibilitychange[0]();
  assert.strictEqual(h.timers.size, 0, "Hiding document must clear pending poll timer");
  const callsWhileHidden = h.fetchCalls.length;
  await bridge.poll();
  assert.strictEqual(h.fetchCalls.length, callsWhileHidden, "poll() must skip fetch while hidden");

  h.setFetchHandler(() => Promise.resolve({
    ok: false,
    status: 304,
    headers: makeHeaders({ ETag: '"etag-recover-2"' }),
  }));
  h.doc.hidden = false;
  h.listeners.visibilitychange[0]();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsWhileHidden + 1, "Becoming visible must trigger immediate poll");
  assert.strictEqual(h.timers.size, 1, "Poll after wake must reschedule timer");

  // 9. Settling in-flight poll while hidden must NOT schedule a new timer
  let resolveInFlight = null;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveInFlight = () => resolve({
      ok: false,
      status: 304,
      headers: makeHeaders({ ETag: '"etag-recover-2"' }),
    });
  }));
  h.fireNextTimer();
  assert.strictEqual(bridge._polling, true);
  h.doc.hidden = true;
  h.listeners.visibilitychange[0]();
  resolveInFlight();
  await flushMicrotasks();
  assert.strictEqual(bridge._polling, false);
  assert.strictEqual(h.timers.size, 0, "Settling fetch while hidden must not schedule a new timer");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"RestBridge backoff Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_map_core_svc_zero_mock_when_disconnected_or_absent(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("class MapCore {");
const end = src.indexOf("class RestBridge {");
assert(start > 0 && end > start, "Could not locate MapCore class");
const mapCoreCode = src.slice(start, end) + "\nmodule.exports = MapCore;";

const sandbox = {
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: { hidden: false },
  KNOWN: { "light.kitchen_ki1": "Kitchen 1" },
  module: { exports: null },
};
vm.runInNewContext(mapCoreCode, sandbox);
const MapCore = sandbox.module.exports;

(async () => {
  const toasts = [];
  let paintCalls = 0;
  let serviceCalls = 0;
  const core = Object.create(MapCore.prototype);
  core.states = {
    "light.kitchen_ki1": {
      entity_id: "light.kitchen_ki1",
      state: "off",
      attributes: { friendly_name: "Kitchen 1" },
    },
  };
  core.anims = new Map();
  core.toast = (msg, err) => toasts.push({ msg, err: !!err });
  core.paintEntity = () => { paintCalls += 1; };
  core.paintTray = () => { paintCalls += 1; };
  core.paintChips = () => { paintCalls += 1; };

  // 1. Absent bridge -> returns false, shows error toast, zero state mutation, zero paint
  core.ha = null;
  const okAbsent = await core._svc("turn_on", { entity_id: "light.kitchen_ki1", brightness: 255 });
  assert.strictEqual(okAbsent, false);
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(core.states["light.kitchen_ki1"].attributes.brightness, undefined);
  assert.strictEqual(paintCalls, 0);
  assert.strictEqual(toasts.length, 1);
  assert.strictEqual(toasts[0].err, true);
  assert.ok(/offline/i.test(toasts[0].msg));

  // 2. Disconnected bridge -> returns false, shows error toast with lastError, zero state mutation, no callService
  core.ha = {
    connected: false,
    lastError: "Home Assistant offline (HTTP 502)",
    callService: async () => { serviceCalls += 1; },
  };
  const okDisc = await core._svc("turn_on", { entity_id: "light.kitchen_ki1", brightness: 200 });
  assert.strictEqual(okDisc, false);
  assert.strictEqual(serviceCalls, 0);
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(core.states["light.kitchen_ki1"].attributes.brightness, undefined);
  assert.strictEqual(paintCalls, 0);
  assert.strictEqual(toasts.length, 2);
  assert.strictEqual(toasts[1].err, true);
  assert.ok(toasts[1].msg.includes("Home Assistant offline (HTTP 502)"));

  // 3. Connected bridge -> calls callService and returns true
  core.ha = {
    connected: true,
    callService: async () => { serviceCalls += 1; },
    refresh: async () => {
      core.states["light.kitchen_ki1"].state = "on";
      core.states["light.kitchen_ki1"].attributes.brightness = 200;
    },
  };
  const okConn = await core._svc("turn_on", { entity_id: "light.kitchen_ki1", brightness: 200 });
  assert.strictEqual(okConn, true);
  assert.strictEqual(serviceCalls, 1);
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
  assert.ok(paintCalls > 0);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"MapCore._svc zero-mock Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_save_layout_proxy_local_debounce_and_direct_ws(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const mcStart = src.indexOf("class MapCore {");
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
assert(mcStart > 0 && rbStart > mcStart && hbStart > rbStart, "Could not locate MapCore/RestBridge classes");
const bundleCode = src.slice(mcStart, hbStart) + "\nmodule.exports = { MapCore, RestBridge };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeEnv(opts) {
  opts = opts || {};
  const store = Object.assign({ amap_origin: "http://127.0.0.1:8400/ham" }, opts.store || {});
  let throwOnSet = null;
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => {
      if (throwOnSet) throw throwOnSet;
      store[k] = String(v);
    },
    removeItem: (k) => { delete store[k]; },
  };

  let nextTimerId = 1;
  const timers = new Map();
  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    return id;
  };
  const clearTimeoutMock = (id) => {
    timers.delete(id);
  };

  const sandbox = {
    localStorage,
    document: { hidden: false, addEventListener: () => {} },
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch: () => Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => null },
      json: () => Promise.resolve([]),
    }),
    WebSocket: class {},
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: () => { throw new Error("setInterval not allowed"); },
    clearInterval: () => {},
    module: { exports: null },
  };

  vm.runInNewContext(bundleCode, sandbox);
  const { MapCore, RestBridge } = sandbox.module.exports;

  const toasts = [];
  const core = Object.create(MapCore.prototype);
  core.L = { rooms: [{ id: "r1" }], lights: [{ id: "light.a", x: 10, y: 20 }] };
  core.states = {};
  core.setBridge = (b) => { core.ha = b; };
  core.setConn = () => {};
  core.setStates = () => {};
  core.paint = () => {};
  core.toast = (msg, err) => toasts.push({ msg, err: !!err });

  return {
    MapCore,
    RestBridge,
    core,
    store,
    timers,
    toasts,
    setThrowOnSet: (err) => { throwOnSet = err; },
  };
}

(async () => {
  // 1. Proxy mode: saveLayout writes amap_layout + amap_layout_at, resolves { target: "local" }, no WS timer, local toast
  {
    const env = makeEnv({ store: { amap_origin: "http://127.0.0.1:8400/ham" } });
    const bridge = new env.RestBridge(env.core);
    await flushMicrotasks();
    env.timers.clear();

    let wsCalls = 0;
    bridge.callWS = () => {
      wsCalls += 1;
      return Promise.reject(new Error("callWS must not be called in proxy mode"));
    };

    const res = await bridge.saveLayout(env.core.L);
    assert.deepStrictEqual(Object.assign({}, res), { target: "local" });
    assert.strictEqual(env.store.amap_layout, JSON.stringify(env.core.L));
    const stamped = parseInt(env.store.amap_layout_at, 10);
    assert.ok(Number.isFinite(stamped) && stamped > 0, "amap_layout_at must be stamped");
    assert.strictEqual(env.timers.size, 0, "Proxy mode saveLayout must not schedule debounce timer");
    assert.strictEqual(wsCalls, 0);

    // MapCore.save() shows non-error local toast
    env.core.L = { rooms: [{ id: "r1" }], lights: [{ id: "light.a", x: 42, y: 84 }] };
    env.core.save();
    await flushMicrotasks();
    assert.strictEqual(env.store.amap_layout, JSON.stringify(env.core.L));
    assert.deepStrictEqual(env.toasts, [{ msg: "layout saved locally", err: false }]);
    assert.strictEqual(env.timers.size, 0);
    assert.strictEqual(wsCalls, 0);
  }

  // 2. Tokenless non-proxy mode: also completes locally with stamp and local toast
  {
    const env = makeEnv({ store: { amap_origin: "http://ha.local:8123" } });
    const bridge = new env.RestBridge(env.core);
    await flushMicrotasks();
    env.timers.clear();
    bridge.token = null;

    env.core.save();
    await flushMicrotasks();
    assert.strictEqual(env.store.amap_layout, JSON.stringify(env.core.L));
    assert.ok(parseInt(env.store.amap_layout_at, 10) > 0);
    assert.deepStrictEqual(env.toasts, [{ msg: "layout saved locally", err: false }]);
    assert.strictEqual(env.timers.size, 0);
  }

  // 3. localStorage failure: rejects cleanly and surfaces save error toast
  {
    const env = makeEnv({ store: { amap_origin: "http://127.0.0.1:8400/ham" } });
    const bridge = new env.RestBridge(env.core);
    await flushMicrotasks();
    env.timers.clear();

    env.setThrowOnSet(new Error("QuotaExceededError"));
    let rejected = null;
    try {
      await bridge.saveLayout(env.core.L);
    } catch (e) {
      rejected = e;
    }
    assert.ok(rejected && rejected.message === "QuotaExceededError");
    assert.strictEqual(env.timers.size, 0);

    env.core.save();
    await flushMicrotasks();
    assert.deepStrictEqual(env.toasts, [{ msg: "save failed: QuotaExceededError", err: true }]);
  }

  // 4. Direct mode: rapid double save settles first Promise as superseded (no toast) and resolves second as ha
  {
    const env = makeEnv({
      store: {
        amap_origin: "http://ha.local:8123",
        hassTokens: JSON.stringify({ access_token: "direct-ha-token" }),
      },
    });
    const bridge = new env.RestBridge(env.core);
    await flushMicrotasks();
    env.timers.clear();
    assert.strictEqual(bridge.isProxyBase(), false);
    assert.strictEqual(bridge.token, "direct-ha-token");

    const wsCalls = [];
    bridge.callWS = (type, extra) => {
      wsCalls.push({ type, extra });
      return Promise.resolve(null);
    };

    const layout1 = { rooms: [{ id: "r1" }], lights: [{ id: "light.a", x: 1, y: 1 }] };
    const layout2 = { rooms: [{ id: "r1" }], lights: [{ id: "light.a", x: 2, y: 2 }] };

    // Test direct RestBridge.saveLayout rapid double save
    const p1 = bridge.saveLayout(layout1);
    assert.strictEqual(env.timers.size, 1);
    const p2 = bridge.saveLayout(layout2);
    assert.strictEqual(env.timers.size, 1, "Second save must cancel previous timer");

    const r1 = await p1;
    assert.deepStrictEqual(Object.assign({}, r1), { target: "superseded" });
    assert.strictEqual(wsCalls.length, 0, "Superseded save must not invoke callWS");

    // Fire the remaining 1200ms debounce timer
    const timerEntry = env.timers.entries().next().value;
    assert.ok(timerEntry, "Expected debounced save timer");
    assert.strictEqual(timerEntry[1].delay, 1200);
    env.timers.delete(timerEntry[0]);
    timerEntry[1].fn();

    const r2 = await p2;
    assert.deepStrictEqual(Object.assign({}, r2), { target: "ha" });
    assert.strictEqual(wsCalls.length, 1);
    assert.strictEqual(wsCalls[0].type, "lovelace/config/save");
    assert.strictEqual(wsCalls[0].extra.url_path, "amap-layout");
    const savedCard = JSON.parse(wsCalls[0].extra.config.views[0].cards[0].content);
    assert.deepStrictEqual(savedCard.layout, layout2);
    assert.ok(parseInt(env.store.amap_layout_at, 10) > 0);

    // Test MapCore.save() with rapid double save in direct mode -> only one HA toast, no toast for superseded
    env.core.L = layout1;
    env.core.save();
    env.core.L = layout2;
    env.core.save();
    await flushMicrotasks();
    assert.strictEqual(env.toasts.length, 0, "Superseded save must not show a toast");

    const coreTimer = env.timers.entries().next().value;
    assert.ok(coreTimer);
    env.timers.delete(coreTimer[0]);
    coreTimer[1].fn();
    await flushMicrotasks();
    assert.deepStrictEqual(env.toasts, [{ msg: "layout saved to Home Assistant", err: false }]);
  }

  // 5. HassBridge contract (resolves undefined) still shows "layout saved to Home Assistant"
  {
    const env = makeEnv();
    env.core.ha = {
      saveLayout: async () => undefined,
    };
    env.core.save();
    await flushMicrotasks();
    assert.deepStrictEqual(env.toasts, [{ msg: "layout saved to Home Assistant", err: false }]);
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"RestBridge saveLayout Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_chromium_boot_outage_offline_guard_and_recovery(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_backoff_test_")
        token_file = os.path.join(tmpdir, "ha_token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_BACKOFF\n")

        ha_online = {"value": False}
        ha_states = [
            {
                "entity_id": "light.kitchen_ki1",
                "state": "on",
                "attributes": {
                    "friendly_name": "Kitchen 1",
                    "brightness": 200,
                    "supported_color_modes": ["brightness"],
                },
            },
            {
                "entity_id": "light.living_room_lr1",
                "state": "off",
                "attributes": {
                    "friendly_name": "Living 1",
                    "supported_color_modes": ["brightness"],
                },
            },
        ]

        class ToggleHAHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if not ha_online["value"]:
                    self.send_response(502)
                    raw = json.dumps({"ok": False, "err": "HA restarting"}).encode("utf-8")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path == "/api/states":
                    raw = json.dumps(ha_states).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        orig_token_file = deck_server.HA_TOKEN_FILE
        orig_ha_url = deck_server.HA_URL
        orig_auth_token = deck_server.AUTH_TOKEN
        orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), ToggleHAHandler)
        mock_ha_thread = threading.Thread(target=mock_ha.serve_forever, daemon=True)
        mock_ha_thread.start()

        deck_token = "test-deck-token-backoff"
        deck_server.AUTH_TOKEN = deck_token
        deck_server.HA_TOKEN_FILE = token_file
        deck_server.HA_URL = f"http://127.0.0.1:{mock_ha.server_port}"

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()

        try:
            with sync_playwright() as pw:
                chrome_path = "/usr/bin/google-chrome"
                launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
                if os.path.exists(chrome_path):
                    launch_kwargs["executable_path"] = chrome_path
                browser = pw.chromium.launch(**launch_kwargs)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(
                        f"http://127.0.0.1:{deck_srv.server_port}/map/?deck_token={deck_token}&layout=reset",
                        wait_until="domcontentloaded",
                    )
                    # Wait for boot failure to register warning chip
                    page.wait_for_function(
                        "() => window.amap && window.amap.bridge && window.amap.bridge.failCount >= 1"
                    )
                    boot_state = page.evaluate(
                        """() => ({
                            connected: window.amap.bridge.connected,
                            hasSim: "sim" in window.amap.bridge,
                            connLabel: window.amap.core.connLabel,
                            connWarn: window.amap.core.connWarn,
                            warnChipText: (document.querySelector("#chips span.warn") || {}).textContent || "",
                        })"""
                    )
                    self.assertFalse(boot_state["connected"])
                    self.assertFalse(boot_state["hasSim"])
                    self.assertTrue(boot_state["connWarn"])
                    self.assertIn("offline", boot_state["connLabel"].lower())
                    self.assertIn("offline", boot_state["warnChipText"].lower())

                    # Tapping a lamp while disconnected shows offline toast and does NOT mutate states
                    tap_ok = page.evaluate('() => window.amap.core.toggle("light.kitchen_ki1")')
                    self.assertFalse(tap_ok)
                    offline_check = page.evaluate(
                        """() => ({
                            hasState: "light.kitchen_ki1" in window.amap.core.states,
                            toast: (document.querySelector("#toast") || {}).textContent || "",
                        })"""
                    )
                    self.assertFalse(offline_check["hasState"])
                    self.assertIn("offline", offline_check["toast"].lower())

                    page.screenshot(path="/tmp/map_offline_boot.png")

                    # Bring HA back online -> backoff poll automatically recovers to live without reload
                    ha_online["value"] = True
                    page.wait_for_function(
                        "() => window.amap.bridge.connected === true && window.amap.core.connLabel === 'live'",
                        timeout=10000,
                    )
                    live_state = page.evaluate(
                        """() => ({
                            connected: window.amap.bridge.connected,
                            failCount: window.amap.bridge.failCount,
                            connLabel: window.amap.core.connLabel,
                            connWarn: window.amap.core.connWarn,
                            kitchenState: window.amap.core.states["light.kitchen_ki1"]
                                ? window.amap.core.states["light.kitchen_ki1"].state
                                : null,
                            warnChipCount: document.querySelectorAll("#chips span.warn").length,
                        })"""
                    )
                    self.assertTrue(live_state["connected"])
                    self.assertEqual(live_state["failCount"], 0)
                    self.assertEqual(live_state["connLabel"], "live")
                    self.assertFalse(live_state["connWarn"])
                    self.assertEqual(live_state["kitchenState"], "on")
                    self.assertEqual(live_state["warnChipCount"], 0)

                    page.screenshot(path="/tmp/map_recovered_live.png")
                finally:
                    browser.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_ha.shutdown()
            mock_ha.server_close()
            deck_server.HA_TOKEN_FILE = orig_token_file
            deck_server.HA_URL = orig_ha_url
            deck_server.AUTH_TOKEN = orig_auth_token
            if orig_kiosk_token is not None:
                os.environ["DECK_KIOSK_TOKEN"] = orig_kiosk_token
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_translated_502_ha_auth_error_classification_and_backoff(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const rbStart = src.indexOf("class RestBridge {");
const rbEnd = src.indexOf("class HassBridge {");
assert(rbStart > 0 && rbEnd > rbStart, "Could not locate RestBridge class");
const restBridgeCode = src.slice(rbStart, rbEnd) + "\nmodule.exports = RestBridge;";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
let nextTimerId = 1;
const timers = new Map();
const scheduledDelays = [];
let fetchHandler = () => Promise.resolve({
  ok: false,
  status: 502,
  headers: { get: () => null },
  json: () => Promise.resolve({
    ok: false,
    err: "Home Assistant authentication failed",
    upstream_status: 401,
  }),
});

const sandbox = {
  localStorage,
  document: { hidden: false, addEventListener: () => {} },
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch: (url, init) => fetchHandler(url, init),
  WebSocket: class {},
  setTimeout: (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    scheduledDelays.push(delay);
    return id;
  },
  clearTimeout: (id) => { timers.delete(id); },
  setInterval: () => 1,
  clearInterval: () => {},
  module: { exports: null },
};
vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const connCalls = [];
const core = {
  states: {},
  setBridge: () => {},
  setConn: (label, warn) => connCalls.push({ label, warn: !!warn }),
  setStates: (m) => { core.states = m; },
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

function fireNextTimer() {
  const first = timers.entries().next();
  assert(!first.done, "Expected pending timer");
  const [id, entry] = first.value;
  timers.delete(id);
  entry.fn();
}

(async () => {
  const bridge = new RestBridge(core);
  await flushMicrotasks();

  assert.strictEqual(bridge.connected, false);
  assert.strictEqual(bridge.failCount, 1);
  assert.strictEqual(bridge.lastErrorStatus, 502);
  const c401 = connCalls[connCalls.length - 1];
  assert.strictEqual(c401.warn, true);
  assert.ok(/home assistant auth failed.*401/i.test(c401.label), "Expected HA auth 401 label, got: " + c401.label);
  assert.strictEqual(scheduledDelays[scheduledDelays.length - 1], 2000);

  fetchHandler = () => Promise.resolve({
    ok: false,
    status: 502,
    headers: { get: () => null },
    json: () => Promise.resolve({
      ok: false,
      err: "Home Assistant authentication failed",
      upstream_status: 403,
    }),
  });
  fireNextTimer();
  await flushMicrotasks();

  assert.strictEqual(bridge.failCount, 2);
  assert.strictEqual(bridge.lastErrorStatus, 502);
  const c403 = connCalls[connCalls.length - 1];
  assert.strictEqual(c403.warn, true);
  assert.ok(/home assistant auth failed.*403/i.test(c403.label), "Expected HA auth 403 label, got: " + c403.label);
  assert.strictEqual(scheduledDelays[scheduledDelays.length - 1], 4000);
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
        self.assertEqual(
            proc.returncode,
            0,
            f"RestBridge translated 502 HA auth test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_chromium_upstream_ha_401_non_blocking_recovery(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ha401_test_")
        token_file = os.path.join(tmpdir, "ha_token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_EXPIRED\n")

        ha_auth_ok = {"value": False}
        ha_states = [
            {
                "entity_id": "light.kitchen_ki1",
                "state": "on",
                "attributes": {
                    "friendly_name": "Kitchen 1",
                    "brightness": 220,
                    "supported_color_modes": ["brightness"],
                },
            },
        ]

        class AuthToggleHAHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if not ha_auth_ok["value"]:
                    raw = json.dumps({"message": "401: Unauthorized HA_RAW_SECRET"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("WWW-Authenticate", 'Bearer realm="home-assistant"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path == "/api/states":
                    raw = json.dumps(ha_states).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        orig_token_file = deck_server.HA_TOKEN_FILE
        orig_ha_url = deck_server.HA_URL
        orig_auth_token = deck_server.AUTH_TOKEN
        orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), AuthToggleHAHandler)
        mock_ha_thread = threading.Thread(target=mock_ha.serve_forever, daemon=True)
        mock_ha_thread.start()

        deck_token = "test-deck-token-ha401"
        deck_server.AUTH_TOKEN = deck_token
        deck_server.HA_TOKEN_FILE = token_file
        deck_server.HA_URL = f"http://127.0.0.1:{mock_ha.server_port}"

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()

        try:
            with sync_playwright() as pw:
                chrome_path = "/usr/bin/google-chrome"
                launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
                if os.path.exists(chrome_path):
                    launch_kwargs["executable_path"] = chrome_path
                browser = pw.chromium.launch(**launch_kwargs)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(
                        f"http://127.0.0.1:{deck_srv.server_port}/map/?deck_token={deck_token}&layout=reset",
                        wait_until="domcontentloaded",
                    )
                    page.wait_for_function(
                        "() => window.amap && window.amap.bridge && window.amap.bridge.failCount >= 1"
                    )
                    degraded = page.evaluate(
                        """() => ({
                            hasAuthOverlay: !!document.getElementById("deckAuthOverlay"),
                            mapVisible: !!document.querySelector("#amap-root .amap"),
                            connected: window.amap.bridge.connected,
                            lastErrorStatus: window.amap.bridge.lastErrorStatus,
                            connLabel: window.amap.core.connLabel,
                            connWarn: window.amap.core.connWarn,
                            warnChipText: (document.querySelector("#chips span.warn") || {}).textContent || "",
                        })"""
                    )
                    self.assertFalse(degraded["hasAuthOverlay"], "Upstream HA 401 must not open #deckAuthOverlay")
                    self.assertTrue(degraded["mapVisible"], "Apartment map must remain visible")
                    self.assertFalse(degraded["connected"])
                    self.assertEqual(degraded["lastErrorStatus"], 502)
                    self.assertTrue(degraded["connWarn"])
                    self.assertIn("auth", degraded["connLabel"].lower())
                    self.assertIn("401", degraded["connLabel"])
                    self.assertIn("auth", degraded["warnChipText"].lower())
                    self.assertIn("401", degraded["warnChipText"])

                    page.screenshot(path="/tmp/map_ha_401_degraded.png")

                    # Rotate/fix HA token -> backoff poll automatically recovers to live without reload
                    ha_auth_ok["value"] = True
                    page.wait_for_function(
                        "() => window.amap.bridge.connected === true && window.amap.core.connLabel === 'live'",
                        timeout=10000,
                    )
                    recovered = page.evaluate(
                        """() => ({
                            hasAuthOverlay: !!document.getElementById("deckAuthOverlay"),
                            connected: window.amap.bridge.connected,
                            failCount: window.amap.bridge.failCount,
                            connLabel: window.amap.core.connLabel,
                            connWarn: window.amap.core.connWarn,
                            warnChipCount: document.querySelectorAll("#chips span.warn").length,
                            kitchenState: window.amap.core.states["light.kitchen_ki1"]
                                ? window.amap.core.states["light.kitchen_ki1"].state
                                : null,
                        })"""
                    )
                    self.assertFalse(recovered["hasAuthOverlay"])
                    self.assertTrue(recovered["connected"])
                    self.assertEqual(recovered["failCount"], 0)
                    self.assertEqual(recovered["connLabel"], "live")
                    self.assertFalse(recovered["connWarn"])
                    self.assertEqual(recovered["warnChipCount"], 0)
                    self.assertEqual(recovered["kitchenState"], "on")

                    page.screenshot(path="/tmp/map_ha_401_recovered.png")
                finally:
                    browser.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_ha.shutdown()
            mock_ha.server_close()
            deck_server.HA_TOKEN_FILE = orig_token_file
            deck_server.HA_URL = orig_ha_url
            deck_server.AUTH_TOKEN = orig_auth_token
            if orig_kiosk_token is not None:
                os.environ["DECK_KIOSK_TOKEN"] = orig_kiosk_token
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_origin_normalization_proxy_settings_and_autoauth_guards(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const rbStart = src.indexOf("class RestBridge {");
const rbEnd = src.indexOf("class HassBridge {");
assert(rbStart > 0 && rbEnd > rbStart, "Could not locate RestBridge class");
const restBridgeCode = src.slice(rbStart, rbEnd) + "\nmodule.exports = RestBridge;";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeHeaders(map) {
  return {
    get: (k) => {
      const target = String(k).toLowerCase();
      for (const key of Object.keys(map || {})) {
        if (key.toLowerCase() === target) return map[key];
      }
      return null;
    },
  };
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({}, opts.store || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  const fetchCalls = [];
  let fetchHandler = opts.fetchHandler || (() => Promise.resolve({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: () => Promise.resolve([]),
  }));
  const timers = new Map();
  let nextTimerId = 1;

  const sandbox = {
    localStorage,
    document: { hidden: false, addEventListener: () => {} },
    location: {
      origin: "http://127.0.0.1:8400",
      pathname: opts.pathname !== undefined ? opts.pathname : "/map/",
      search: "?kiosk=1",
    },
    URLSearchParams,
    fetch: (url, init) => {
      fetchCalls.push({ url, init });
      return fetchHandler(url, init);
    },
    WebSocket: class { close() {} },
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout: (id) => { timers.delete(id); },
    setInterval: () => { throw new Error("setInterval not allowed"); },
    clearInterval: () => {},
    module: { exports: null },
  };
  vm.runInNewContext(restBridgeCode, sandbox);
  const RestBridge = sandbox.module.exports;

  const connCalls = [];
  const core = {
    states: {},
    setBridge: () => {},
    setConn: (label, warn) => connCalls.push({ label, warn: !!warn }),
    setStates: (m) => { core.states = m; },
    L: { rooms: [], lights: [] },
    paint: () => {},
    toast: () => {},
  };

  return {
    RestBridge,
    store,
    fetchCalls,
    connCalls,
    core,
    timers,
    setFetchHandler: (fn) => { fetchHandler = fn; },
  };
}

(async () => {
  // 1. Saving "/ham" and "" under /map/ normalizes to location.origin + "/ham", clears token, uses ?scope=map + ETag/304
  {
    let etagSeen = null;
    const h = makeHarness({
      store: { amap_origin: "http://ha.local:8123", amap_token: "direct-secret" },
      fetchHandler: (url, init) => {
        if (init && init.headers && init.headers["If-None-Match"]) {
          etagSeen = init.headers["If-None-Match"];
          return Promise.resolve({
            ok: false,
            status: 304,
            headers: makeHeaders({ ETag: '"etag-proxy-1"' }),
          });
        }
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: makeHeaders({ ETag: '"etag-proxy-1"' }),
          json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
        });
      },
    });
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();
    assert.strictEqual(bridge.isProxyBase(), false);
    assert.strictEqual(bridge.token, "direct-secret");

    // Apply "/ham"
    const beforeRel = h.fetchCalls.length;
    bridge.applySettings({ origin: "  /ham/  ", token: "stale-tok" });
    await flushMicrotasks();
    assert.strictEqual(bridge.base, "http://127.0.0.1:8400/ham");
    assert.strictEqual(bridge.isProxyBase(), true);
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(h.store.amap_token, undefined);
    assert.strictEqual(h.fetchCalls[beforeRel].url, "http://127.0.0.1:8400/ham/api/states?scope=map");
    assert.strictEqual(h.fetchCalls[beforeRel].init.headers.Authorization, undefined);
    assert.strictEqual(bridge._etag, '"etag-proxy-1"');

    // Poll sends If-None-Match and handles 304
    await bridge.poll();
    assert.strictEqual(etagSeen, '"etag-proxy-1"');
    assert.strictEqual(bridge.connected, true);

    // Apply blank origin "" -> stays on /ham proxy
    const beforeBlank = h.fetchCalls.length;
    bridge.applySettings({ origin: "" });
    await flushMicrotasks();
    assert.strictEqual(bridge.base, "http://127.0.0.1:8400/ham");
    assert.strictEqual(bridge.isProxyBase(), true);
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(h.fetchCalls[beforeBlank].url, "http://127.0.0.1:8400/ham/api/states?scope=map");
  }

  // 2. autoAuth() rejects text/html, non-text content-types, and malformed bodies (newlines, <, >, spaces, control chars)
  const badCases = [
    {
      name: "text/html response",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/html; charset=utf-8" }), text: () => Promise.resolve("valid_looking_token") },
    },
    {
      name: "application/json non-text response",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "application/json" }), text: () => Promise.resolve("valid_looking_token") },
    },
    {
      name: "HTML body with angle brackets and newline",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/plain" }), text: () => Promise.resolve("<!DOCTYPE html>\n<html><body>map</body></html>") },
    },
    {
      name: "body containing internal newline",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/plain" }), text: () => Promise.resolve("tok1\ntok2") },
    },
    {
      name: "body containing < or >",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/plain" }), text: () => Promise.resolve("abc<def>") },
    },
    {
      name: "body containing spaces",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/plain" }), text: () => Promise.resolve("not a token") },
    },
    {
      name: "body containing control char",
      resp: { ok: true, status: 200, headers: makeHeaders({ "Content-Type": "text/plain" }), text: () => Promise.resolve("abc\x07def") },
    },
  ];
  for (const tc of badCases) {
    const h = makeHarness({
      store: { amap_origin: "http://ha.local:8123" },
      fetchHandler: (url) => {
        if (String(url).includes("amap.session")) return Promise.resolve(tc.resp);
        return Promise.resolve({ ok: false, status: 401, headers: makeHeaders({}) });
      },
    });
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();
    assert.strictEqual(bridge.token, null, tc.name + ": bridge.token must remain null");
    assert.strictEqual(h.store.amap_token, undefined, tc.name + ": localStorage.amap_token must remain unset");
    assert.strictEqual(bridge.connected, false, tc.name + ": bridge must remain disconnected");
  }

  // 3. autoAuth() accepts valid text/plain token and connects
  {
    const h = makeHarness({
      store: { amap_origin: "http://ha.local:8123" },
      fetchHandler: (url) => {
        if (String(url).includes("amap.session")) {
          return Promise.resolve({
            ok: true,
            status: 200,
            headers: makeHeaders({ "Content-Type": "text/plain; charset=utf-8" }),
            text: () => Promise.resolve("valid.session.token\n"),
          });
        }
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: makeHeaders({}),
          json: () => Promise.resolve([]),
        });
      },
    });
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();
    assert.strictEqual(bridge.token, "valid.session.token");
    assert.strictEqual(h.store.amap_token, "valid.session.token");
    assert.strictEqual(bridge.connected, true);
  }

  // 4. Reload (init) cleans corrupted HTML token on custom origin while preserving valid custom origin
  {
    const h = makeHarness({
      store: {
        amap_origin: "http://ha.local:8123",
        amap_token: "<!DOCTYPE html>\n<html>",
      },
      fetchHandler: () => Promise.resolve({ ok: false, status: 404, headers: makeHeaders({}) }),
    });
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();
    assert.strictEqual(bridge.base, "http://ha.local:8123");
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(h.store.amap_token, undefined);
  }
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
        self.assertEqual(
            proc.returncode,
            0,
            f"RestBridge origin/autoAuth Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_chromium_settings_dialog_proxy_save_and_custom_reload(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_settings_test_")
        token_file = os.path.join(tmpdir, "ha_token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_SETTINGS\n")

        ha_states = [
            {
                "entity_id": "light.kitchen_ki1",
                "state": "on",
                "attributes": {
                    "friendly_name": "Kitchen 1",
                    "brightness": 210,
                    "supported_color_modes": ["brightness"],
                },
            },
        ]

        class LiveHAHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/api/states":
                    raw = json.dumps(ha_states).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        orig_token_file = deck_server.HA_TOKEN_FILE
        orig_ha_url = deck_server.HA_URL
        orig_auth_token = deck_server.AUTH_TOKEN
        orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), LiveHAHandler)
        mock_ha_thread = threading.Thread(target=mock_ha.serve_forever, daemon=True)
        mock_ha_thread.start()

        deck_token = "test-deck-token-settings"
        deck_server.AUTH_TOKEN = deck_token
        deck_server.HA_TOKEN_FILE = token_file
        deck_server.HA_URL = f"http://127.0.0.1:{mock_ha.server_port}"

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()

        try:
            with sync_playwright() as pw:
                chrome_path = "/usr/bin/google-chrome"
                launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
                if os.path.exists(chrome_path):
                    launch_kwargs["executable_path"] = chrome_path
                browser = pw.chromium.launch(**launch_kwargs)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    scope_map_requests = []
                    page.on(
                        "request",
                        lambda req: scope_map_requests.append(req.url)
                        if "/ham/api/states" in req.url
                        else None,
                    )
                    base_url = f"http://127.0.0.1:{deck_srv.server_port}"
                    page.goto(
                        f"{base_url}/map/?kiosk=1&deck_token={deck_token}&layout=reset",
                        wait_until="domcontentloaded",
                    )
                    page.wait_for_function(
                        "() => window.amap && window.amap.bridge && window.amap.bridge.connected === true"
                    )

                    # Open #dlgSettings via #bGear and verify updated Origin label/placeholder
                    page.click("#bGear")
                    page.wait_for_selector("#dlgSettings[open]")
                    dlg_info = page.evaluate(
                        """() => {
                            const originInp = document.querySelector("#origin");
                            const label = originInp ? originInp.previousElementSibling : null;
                            return {
                                label: label ? label.textContent : "",
                                placeholder: originInp ? originInp.getAttribute("placeholder") : "",
                                value: originInp ? originInp.value : "",
                            };
                        }"""
                    )
                    self.assertIn("/ham", dlg_info["label"])
                    self.assertIn("proxy", dlg_info["label"].lower())
                    self.assertIn("/ham", dlg_info["placeholder"])

                    page.screenshot(path="/tmp/map_settings_dialog.png")

                    # Save "/ham" -> stays on proxy with ?scope=map and ETag
                    page.fill("#origin", "/ham")
                    page.click("#saveSettings")
                    page.wait_for_function(
                        "() => window.amap.bridge.connected === true && window.amap.bridge.isProxyBase() === true"
                    )
                    after_rel = page.evaluate(
                        """() => ({
                            base: window.amap.bridge.base,
                            isProxy: window.amap.bridge.isProxyBase(),
                            token: window.amap.bridge.token,
                            etag: window.amap.bridge._etag,
                            storedToken: localStorage.getItem("amap_token"),
                        })"""
                    )
                    self.assertEqual(after_rel["base"], f"{base_url}/ham")
                    self.assertTrue(after_rel["isProxy"])
                    self.assertIsNone(after_rel["token"])
                    self.assertIsNone(after_rel["storedToken"])
                    self.assertTrue(after_rel["etag"])
                    self.assertTrue(any("scope=map" in u for u in scope_map_requests))

                    # Save blank origin "" -> stays on proxy with ?scope=map
                    page.click("#bGear")
                    page.wait_for_selector("#dlgSettings[open]")
                    page.fill("#origin", "")
                    page.click("#saveSettings")
                    page.wait_for_function(
                        "() => window.amap.bridge.connected === true && window.amap.bridge.isProxyBase() === true"
                    )
                    after_blank = page.evaluate(
                        """() => ({
                            base: window.amap.bridge.base,
                            isProxy: window.amap.bridge.isProxyBase(),
                            token: window.amap.bridge.token,
                            storedToken: localStorage.getItem("amap_token"),
                        })"""
                    )
                    self.assertEqual(after_blank["base"], f"{base_url}/ham")
                    self.assertTrue(after_blank["isProxy"])
                    self.assertIsNone(after_blank["token"])
                    self.assertIsNone(after_blank["storedToken"])

                    page.screenshot(path="/tmp/map_proxy_saved_live.png")

                    # Custom direct origin + valid token survive page reload
                    page.evaluate(
                        """() => {
                            localStorage.setItem("amap_origin", "http://127.0.0.1:9999");
                            localStorage.setItem("amap_token", "custom.valid.token");
                        }"""
                    )
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_function("() => window.amap && window.amap.bridge")
                    custom_reload = page.evaluate(
                        """() => ({
                            origin: localStorage.getItem("amap_origin"),
                            token: localStorage.getItem("amap_token"),
                            base: window.amap.bridge.base,
                            bridgeToken: window.amap.bridge.token,
                        })"""
                    )
                    self.assertEqual(custom_reload["origin"], "http://127.0.0.1:9999")
                    self.assertEqual(custom_reload["token"], "custom.valid.token")
                    self.assertEqual(custom_reload["base"], "http://127.0.0.1:9999")
                    self.assertEqual(custom_reload["bridgeToken"], "custom.valid.token")

                    # Corrupted HTML token is cleared on reload
                    page.evaluate(
                        """() => {
                            localStorage.setItem("amap_origin", "http://127.0.0.1:9999");
                            localStorage.setItem("amap_token", "<!DOCTYPE html>\\n<html>bad</html>");
                        }"""
                    )
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_function("() => window.amap && window.amap.bridge")
                    corrupt_reload = page.evaluate(
                        """() => ({
                            origin: localStorage.getItem("amap_origin"),
                            token: localStorage.getItem("amap_token"),
                            bridgeToken: window.amap.bridge.token,
                        })"""
                    )
                    self.assertEqual(corrupt_reload["origin"], "http://127.0.0.1:9999")
                    self.assertIsNone(corrupt_reload["token"])
                    self.assertIsNone(corrupt_reload["bridgeToken"])
                finally:
                    browser.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_ha.shutdown()
            mock_ha.server_close()
            deck_server.HA_TOKEN_FILE = orig_token_file
            deck_server.HA_URL = orig_ha_url
            deck_server.AUTH_TOKEN = orig_auth_token
            if orig_kiosk_token is not None:
                os.environ["DECK_KIOSK_TOKEN"] = orig_kiosk_token
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
