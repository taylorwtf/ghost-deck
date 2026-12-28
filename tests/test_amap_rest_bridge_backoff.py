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
        svc_start = src.index("async _svc(svc, data, opts) {")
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

    def test_ws_lifecycle_event_parsing_auth_invalid_and_teardown(self):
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

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({
    amap_origin: "http://ha.local:8123",
    hassTokens: JSON.stringify({ access_token: "direct-token-1" }),
  }, opts.store || {});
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
    removeEventListener: (ev, fn) => {
      const list = listeners[ev];
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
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

  const sockets = [];
  let wsThrow = false;
  class FakeWebSocket {
    constructor(url) {
      if (wsThrow) throw new Error("ws constructor blocked");
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.closedCount = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;
      sockets.push(this);
    }
    send(data) {
      this.sent.push(JSON.parse(data));
    }
    close() {
      this.closedCount += 1;
      this.readyState = 3;
    }
  }

  let fetchHandler = opts.fetchHandler || (() => Promise.resolve({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "etag" ? '"etag-1"' : null) },
    json: () => Promise.resolve([
      { entity_id: "light.kitchen_ki1", state: "off", attributes: { brightness: 0 } },
    ]),
  }));

  const sandbox = {
    localStorage,
    document: doc,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch: (url, init) => fetchHandler(url, init),
    WebSocket: FakeWebSocket,
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: () => { throw new Error("setInterval not allowed"); },
    clearInterval: () => {},
    module: { exports: null },
  };

  vm.runInNewContext(restBridgeCode, sandbox);
  const RestBridge = sandbox.module.exports;

  const connCalls = [];
  const paintedEntities = [];
  const dayCalls = [];
  let chipsCalls = 0;
  const core = {
    states: {},
    setBridge: () => {},
    setConn: (label, warn) => connCalls.push({ label, warn: !!warn }),
    setStates: (m) => { core.states = m; },
    setDay: (on) => dayCalls.push(!!on),
    paintEntity: (id) => paintedEntities.push(id),
    paintChips: () => { chipsCalls += 1; },
    L: { rooms: [], lights: [] },
    paint: () => {},
    toast: () => {},
  };

  return {
    RestBridge,
    core,
    doc,
    listeners,
    timers,
    sockets,
    connCalls,
    paintedEntities,
    dayCalls,
    getChipsCalls: () => chipsCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    setWsThrow: (v) => { wsThrow = !!v; },
  };
}

(async () => {
  // 1. Standard HA state_changed (m.event.data.new_state) + sun.sun + malformed JSON tolerance
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    assert.strictEqual(h.sockets.length, 1, "Direct token mode should open WebSocket");
    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();
    assert.deepStrictEqual(ws.sent[0], { type: "auth", access_token: "direct-token-1" });

    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });
    assert.strictEqual(bridge._wsAuthed, true);
    assert.strictEqual(ws.sent[1].type, "subscribe_events");
    assert.strictEqual(ws.sent[1].event_type, "state_changed");

    // Malformed JSON frames must not throw and must keep WS session healthy
    assert.doesNotThrow(() => ws.onmessage({ data: "{not valid json" }));
    assert.doesNotThrow(() => ws.onmessage({ data: "null" }));
    assert.doesNotThrow(() => ws.onmessage({ data: "" }));

    const genBefore = bridge._stateGen;
    assert.strictEqual(bridge._etag, '"etag-1"');
    const chipsBefore = h.getChipsCalls();

    ws.onmessage({
      data: JSON.stringify({
        id: 1,
        type: "event",
        event: {
          event_type: "state_changed",
          data: {
            entity_id: "light.kitchen_ki1",
            new_state: {
              entity_id: "light.kitchen_ki1",
              state: "on",
              attributes: { brightness: 180 },
            },
          },
        },
      }),
    });

    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on");
    assert.strictEqual(h.core.states["light.kitchen_ki1"].attributes.brightness, 180);
    assert.strictEqual(bridge._stateGen, genBefore + 1, "_stateGen must increment");
    assert.strictEqual(bridge._etag, null, "ETag must be invalidated");
    assert.deepStrictEqual(h.paintedEntities, ["light.kitchen_ki1"]);
    assert.strictEqual(h.getChipsCalls(), chipsBefore + 1, "HUD chips must repaint on light event");

    // sun.sun event updates daylight state and chips
    ws.onmessage({
      data: JSON.stringify({
        id: 1,
        type: "event",
        event: {
          event_type: "state_changed",
          data: {
            entity_id: "sun.sun",
            new_state: { entity_id: "sun.sun", state: "below_horizon", attributes: {} },
          },
        },
      }),
    });
    assert.deepStrictEqual(h.dayCalls, [false]);
    assert.strictEqual(h.getChipsCalls(), chipsBefore + 2);
  }

  // 2. 4+ ws.onclose events while disconnected must NOT overwrite offline/HTTP auth error with live label
  {
    const h = makeHarness({
      fetchHandler: () => Promise.resolve({ ok: false, status: 502, headers: { get: () => null } }),
    });
    const bridge = new h.RestBridge(h.core);
    bridge.autoTried = true;
    await flushMicrotasks();
    // Simulate a poll failure so bridge.connected === false and offline chip is shown
    bridge._onPollFailure({ status: 502 });
    assert.strictEqual(bridge.connected, false);
    const offlineLabel = h.connCalls[h.connCalls.length - 1].label;
    assert.ok(/offline/i.test(offlineLabel));

    for (let i = 0; i < 5; i++) {
      bridge.wsConnect();
      const ws = h.sockets[h.sockets.length - 1];
      ws.onclose();
    }
    const labels = h.connCalls.map((c) => c.label);
    assert.ok(
      !labels.some((l) => /live \(websocket down, polling\)/i.test(l)),
      "Disconnected bridge must never set live (websocket down, polling), got: " + JSON.stringify(labels)
    );
    assert.strictEqual(h.connCalls[h.connCalls.length - 1].label, offlineLabel);

    // WebSocket constructor throw while disconnected must not set live (websocket unavailable)
    h.setWsThrow(true);
    bridge.closeWS();
    bridge.wsConnect();
    assert.ok(
      !h.connCalls.some((c) => /live \(websocket unavailable\)/i.test(c.label)),
      "Disconnected bridge must never set live (websocket unavailable)"
    );
  }

  // 3. auth_invalid closes socket, rejects pending callWS immediately, clears 9s timers, schedules zero reconnects
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    // Clear poll timer so we only observe WS timers
    bridge.clearPollTimer();
    assert.strictEqual(h.timers.size, 0);

    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();
    // Queue a callWS before auth_ok (registers 1200ms delayed-send timer)
    const pendingBeforeAuth = bridge.callWS("lovelace/config", { url_path: "amap-layout" });
    assert.strictEqual(h.timers.size, 1, "Delayed callWS timer should be tracked");

    ws.onmessage({ data: JSON.stringify({ type: "auth_invalid", message: "Invalid access token" }) });
    assert.strictEqual(ws.closedCount, 1, "auth_invalid must close socket");
    assert.strictEqual(bridge.ws, null);
    assert.strictEqual(bridge._wsAuthFailed, true);
    assert.strictEqual(h.timers.size, 0, "auth_invalid must cancel callWS timers and schedule zero reconnect timers");

    let err = null;
    try {
      await pendingBeforeAuth;
    } catch (e) {
      err = e;
    }
    assert.ok(err && /Invalid access token/i.test(err.message), "Pending callWS must reject with auth_invalid message");
    assert.ok(/auth failed/i.test(h.connCalls[h.connCalls.length - 1].label));

    // Subsequent wsConnect() while _wsAuthFailed === true must be a no-op
    const countBefore = h.sockets.length;
    bridge.wsConnect();
    assert.strictEqual(h.sockets.length, countBefore, "wsConnect must not retry after auth_invalid");
  }

  // 4. callWS: waits for auth_ok, flushes on auth_ok, clears 9s timer on result, rejects immediately on close
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();
    bridge.clearPollTimer();

    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();

    // Call before auth_ok -> waits in _wsCallTimers, then flushes on auth_ok
    const p1 = bridge.callWS("lovelace/config", { url_path: "amap-layout" });
    assert.strictEqual(h.timers.size, 1, "1200ms wait timer scheduled");
    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });
    // Now flushed -> 1200ms timer cleared, 9000ms request timer active
    assert.strictEqual(h.timers.size, 1, "9000ms request timer should be active");
    const cmd1 = ws.sent.find((m) => m.type === "lovelace/config");
    assert.ok(cmd1, "callWS should flush immediately on auth_ok");

    // Result arrives -> resolves and clears 9000ms timer
    ws.onmessage({ data: JSON.stringify({ id: cmd1.id, type: "result", success: true, result: { ok: 1 } }) });
    const res1 = await p1;
    assert.deepStrictEqual(Object.assign({}, res1), { ok: 1 });
    assert.strictEqual(h.timers.size, 0, "Result must clear 9000ms timeout timer");

    // In-flight callWS when socket closes -> rejects immediately and clears 9000ms timer
    const p2 = bridge.callWS("lovelace/config/save", { url_path: "amap-layout" });
    assert.strictEqual(h.timers.size, 1, "9000ms timer active for p2");
    ws.onclose();
    // Reconnect timer is now the only timer; 9000ms timer must be cleared
    const activeDelays = Array.from(h.timers.values()).map((t) => t.delay);
    assert.ok(!activeDelays.includes(9000), "9000ms timer must be cleared on socket close");
    let closeErr = null;
    try {
      await p2;
    } catch (e) {
      closeErr = e;
    }
    assert.ok(closeErr && /closed/i.test(closeErr.message), "p2 must reject immediately on socket close");
  }

  // 5. applySettings closes prior socket, cancels _wsTimer, resets wsRetry, ignores late callbacks from old socket
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    const oldWs = h.sockets[0];
    oldWs.readyState = 1;
    oldWs.onopen();
    oldWs.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });

    // Force a close to create a pending _wsTimer and non-zero wsRetry
    oldWs.onclose();
    assert.strictEqual(bridge.wsRetry, 1);
    assert.ok(bridge._wsTimer !== null, "Pending _wsTimer should exist");

    // Reconnect and open another socket, then call applySettings
    bridge.wsConnect();
    const replacedWs = h.sockets[1];
    replacedWs.readyState = 1;
    const savedReplacedOnClose = replacedWs.onclose;

    bridge.applySettings({
      origin: "http://ha2.local:8123",
      token: "direct-token-2",
      bmode: "instant",
    });
    assert.strictEqual(replacedWs.closedCount, 1, "applySettings must close prior socket");
    assert.strictEqual(bridge._wsTimer, null, "applySettings must cancel pending _wsTimer");
    assert.strictEqual(bridge.wsRetry, 0, "applySettings must reset wsRetry");

    await flushMicrotasks();
    const newWs = h.sockets[h.sockets.length - 1];
    assert.ok(newWs !== replacedWs && newWs.url.indexOf("ha2.local:8123") >= 0);

    // Late callbacks from replaced socket must be ignored and must not null bridge.ws or bump wsRetry
    replacedWs.onclose();
    savedReplacedOnClose();
    replacedWs.onmessage({ data: JSON.stringify({ type: "auth_invalid" }) });
    assert.strictEqual(bridge.ws, newWs, "Late onclose from old socket must not null new ws");
    assert.strictEqual(bridge.wsRetry, 0, "Late onclose from old socket must not increment wsRetry");
    assert.strictEqual(bridge._wsAuthFailed, false, "Late auth_invalid from old socket must be ignored");
  }

  // 6. document.hidden pauses WS + clears _wsTimer, visible resumes WS in direct mode (and stays off in proxy mode)
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    const ws1 = h.sockets[0];
    ws1.readyState = 1;
    assert.strictEqual(bridge.connected, true);

    h.doc.hidden = true;
    h.listeners.visibilitychange[0]();
    assert.strictEqual(ws1.closedCount, 1, "Hiding document must close active WS");
    assert.strictEqual(bridge.ws, null);
    assert.strictEqual(bridge._wsTimer, null);
    assert.strictEqual(h.timers.size, 0, "Hiding document must clear all poll and WS timers");

    // Returning to visible reconnects WS immediately when connected === true in direct-token mode
    h.doc.hidden = false;
    h.listeners.visibilitychange[0]();
    assert.strictEqual(h.sockets.length, 2, "Returning to visible must reconnect WS in direct-token mode");
    assert.strictEqual(bridge.ws, h.sockets[1]);

    // destroy() cleans up everything including visibilitychange listener
    const ws2 = h.sockets[1];
    bridge.destroy();
    assert.strictEqual(ws2.closedCount, 1, "destroy() must close active WS");
    assert.strictEqual(bridge.ws, null);
    assert.strictEqual(h.timers.size, 0, "destroy() must clear all timers");
    assert.strictEqual((h.listeners.visibilitychange || []).length, 0, "destroy() must remove visibilitychange listener");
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
            f"RestBridge WS lifecycle Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_apply_settings_resets_layout_sync_and_cancels_pending_save(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const pStart = src.indexOf("const P =");
const mcStart = src.indexOf("class MapCore {");
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
assert.ok(pStart >= 0 && mcStart > pStart && rbStart > mcStart && hbStart > rbStart);

const code = [
  src.slice(pStart, mcStart),
  src.slice(rbStart, hbStart),
  "module.exports = { DEFAULT, validateLayout, RestBridge };"
].join("\n");

function flushMicrotasks() {
  return new Promise((resolve) => setImmediate(resolve));
}

function makeHarness() {
  let nextTimerId = 1;
  const timers = new Map();
  const sockets = [];
  const store = {
    amap_origin: "http://ha1.local:8123",
    hassTokens: JSON.stringify({ access_token: "tok-1" }),
    amap_layout_at: "1700000000000",
  };
  const listeners = {};
  const doc = {
    hidden: false,
    addEventListener: (ev, fn) => {
      if (!listeners[ev]) listeners[ev] = [];
      listeners[ev].push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter((f) => f !== fn);
    },
  };

  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.closedCount = 0;
      sockets.push(this);
    }
    send(data) {
      this.sent.push(JSON.parse(data));
    }
    close() {
      this.closedCount += 1;
      this.readyState = 3;
    }
  }

  const sandbox = {
    localStorage: {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    },
    location: { origin: "http://ha1.local:8123" },
    document: doc,
    WebSocket: FakeWebSocket,
    fetch: () => Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => null },
      json: () => Promise.resolve([]),
    }),
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout: (id) => {
      timers.delete(id);
    },
    Date,
    Math,
    JSON,
    Object,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    Promise,
    Error,
    parseInt,
    encodeURIComponent,
    module: { exports: null },
  };
  vm.runInNewContext(code, sandbox);
  const { DEFAULT, RestBridge } = sandbox.module.exports;

  const toasts = [];
  const core = {
    L: JSON.parse(JSON.stringify(DEFAULT)),
    states: {},
    toasts,
    mergeEntities: () => {},
    setBridge: () => {},
    setConn: () => {},
    setStates: (m) => { core.states = m; },
    paint: () => {},
    toast: (msg, isErr) => { toasts.push({ msg, isErr: !!isErr }); },
  };

  return { RestBridge, DEFAULT, core, store, timers, sockets };
}

(async () => {
  // 1. Origin switch cancels armed _saveT, increments _layoutGen, resets _layoutPulled/_pullingLayout,
  //    clears amap_layout_at, and triggers a fresh pullLayout() on reconnect.
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    // Mark initial layout as pulled and arm a pending 1200ms save
    bridge._layoutPulled = true;
    bridge._pullingLayout = false;
    const genBefore = bridge._layoutGen;
    const savePromise = bridge.saveLayout(h.core.L);
    assert.ok(bridge._saveT !== null, "Pending _saveT must be armed");
    assert.ok(h.store.amap_layout_at, "amap_layout_at must be stamped");

    let pullCalls = 0;
    const origPull = bridge.pullLayout.bind(bridge);
    bridge.pullLayout = function() {
      pullCalls += 1;
      return origPull();
    };

    bridge.applySettings({
      origin: "http://ha2.local:8123",
      token: "tok-1",
      bmode: "instant",
    });

    const saveRes = await savePromise;
    assert.strictEqual(saveRes && saveRes.target, "superseded", "Origin switch must supersede pending save");
    assert.strictEqual(bridge._saveT, null, "Origin switch must clear _saveT");
    assert.strictEqual(bridge._layoutGen, genBefore + 1, "Origin switch must increment _layoutGen");
    assert.strictEqual(bridge._layoutPulled, false, "Origin switch must reset _layoutPulled");
    assert.strictEqual(bridge._pullingLayout, false, "Origin switch must reset _pullingLayout");
    assert.strictEqual(h.store.amap_layout_at, undefined, "Origin switch must remove amap_layout_at");

    await flushMicrotasks();
    assert.strictEqual(pullCalls, 1, "Reconnect after origin switch must trigger a fresh pullLayout()");
    const newWs = h.sockets[h.sockets.length - 1];
    assert.ok(newWs.url.indexOf("ha2.local:8123") >= 0);
    newWs.readyState = 1;
    newWs.onopen();
    newWs.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });
    assert.ok(
      newWs.sent.some((m) => m.type === "lovelace/config"),
      "New server socket must receive lovelace/config pull"
    );
    assert.ok(
      !newWs.sent.some((m) => m.type === "lovelace/config/save"),
      "Cancelled save from previous origin must never be sent to new server"
    );
  }

  // 2. Token switch (same origin) cancels armed _saveT, increments _layoutGen, resets _layoutPulled,
  //    preserves amap_layout_at, and triggers a fresh pullLayout().
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    bridge._layoutPulled = true;
    const genBefore = bridge._layoutGen;
    const savePromise = bridge.saveLayout(h.core.L);
    const stampedAt = h.store.amap_layout_at;
    assert.ok(bridge._saveT !== null);

    let pullCalls = 0;
    bridge.pullLayout = () => {
      pullCalls += 1;
      return Promise.resolve();
    };

    bridge.applySettings({
      origin: "http://ha1.local:8123",
      token: "tok-2",
      bmode: "instant",
    });

    const saveRes = await savePromise;
    assert.strictEqual(saveRes && saveRes.target, "superseded", "Token switch must supersede pending save");
    assert.strictEqual(bridge._saveT, null, "Token switch must clear _saveT");
    assert.strictEqual(bridge._layoutGen, genBefore + 1, "Token switch must increment _layoutGen");
    assert.strictEqual(bridge._layoutPulled, false, "Token switch must reset _layoutPulled");
    assert.strictEqual(h.store.amap_layout_at, stampedAt, "Token switch on same origin must preserve amap_layout_at");

    await flushMicrotasks();
    assert.strictEqual(pullCalls, 1, "Reconnect after token switch must trigger a fresh pullLayout()");
  }

  // 3. Changing only bmode or voiceUrl (same origin and token) preserves _layoutPulled, _layoutGen,
  //    amap_layout_at, and armed _saveT.
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    bridge._layoutPulled = true;
    const genBefore = bridge._layoutGen;
    let settled = false;
    const savePromise = bridge.saveLayout(h.core.L).then((r) => { settled = true; return r; });
    const armedTimer = bridge._saveT;
    const stampedAt = h.store.amap_layout_at;
    assert.ok(armedTimer !== null);

    let pullCalls = 0;
    bridge.pullLayout = () => {
      pullCalls += 1;
      return Promise.resolve();
    };

    bridge.applySettings({
      origin: "http://ha1.local:8123/",
      token: "tok-1",
      voiceUrl: "http://voice.local:9000",
      bmode: "smooth",
    });

    await flushMicrotasks();
    assert.strictEqual(bridge._saveT, armedTimer, "bmode/voiceUrl edit must keep _saveT armed");
    assert.strictEqual(settled, false, "bmode/voiceUrl edit must not supersede pending save");
    assert.strictEqual(bridge._layoutGen, genBefore, "bmode/voiceUrl edit must not increment _layoutGen");
    assert.strictEqual(bridge._layoutPulled, true, "bmode/voiceUrl edit must keep _layoutPulled true");
    assert.strictEqual(h.store.amap_layout_at, stampedAt, "bmode/voiceUrl edit must preserve amap_layout_at");
    assert.strictEqual(pullCalls, 0, "bmode/voiceUrl edit must not trigger a fresh pullLayout()");

    bridge.destroy();
    const res = await savePromise;
    assert.strictEqual(res && res.target, "superseded");
  }

  // 4. Stale in-flight pullLayout() settling after origin switch is ignored via _layoutGen
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    const origRoomId = h.core.L.rooms[0].id;
    let resolveStalePull;
    bridge._layoutPulled = false;
    bridge._pullingLayout = false;
    bridge.callWS = () => new Promise((res) => { resolveStalePull = res; });

    const stalePullP = bridge.pullLayout();
    assert.strictEqual(bridge._pullingLayout, true);

    bridge.applySettings({
      origin: "http://ha2.local:8123",
      token: "tok-2",
      bmode: "instant",
    });

    // Stale response from ha1 arrives after switching to ha2
    const staleLayout = {
      meta: { name: "Stale HA1", grid: 25, planRev: h.DEFAULT.meta.planRev },
      rooms: [{ id: "stale_ha1", name: "Stale", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [],
    };
    resolveStalePull({
      views: [{ title: "internal", cards: [{ type: "markdown", content: JSON.stringify({
        __kind: h.RestBridge.STORE_MARK,
        at: "2026-06-01T12:00:00.000Z",
        layout: staleLayout,
      }) }] }],
    });
    await stalePullP;
    assert.strictEqual(h.core.L.rooms[0].id, origRoomId, "Stale pullLayout from previous origin must not overwrite core.L");
    assert.strictEqual(bridge._layoutPulled, false, "Stale pullLayout from previous origin must not mark new origin as pulled");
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
            f"RestBridge applySettings layout sync test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_ws_auth_completion_and_stalled_layout_pull_recovery(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const pStart = src.indexOf("const P =");
const mcStart = src.indexOf("class MapCore {");
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
assert.ok(pStart >= 0 && mcStart > pStart && rbStart > mcStart && hbStart > rbStart);

const code = [
  src.slice(pStart, mcStart),
  src.slice(rbStart, hbStart),
  "module.exports = { DEFAULT, validateLayout, RestBridge };"
].join("\n");

function flushMicrotasks() {
  return new Promise((resolve) => setImmediate(resolve));
}

function makeLayoutCard(RestBridge, DEFAULT, roomId, roomName) {
  const layout = {
    meta: { name: roomName, grid: 25, planRev: DEFAULT.meta.planRev },
    rooms: [{ id: roomId, name: roomName, p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
    lights: [],
  };
  return {
    views: [{
      title: "internal",
      cards: [{
        type: "markdown",
        content: JSON.stringify({
          __kind: RestBridge.STORE_MARK,
          at: "2026-06-01T12:00:00.000Z",
          layout,
        }),
      }],
    }],
  };
}

function makeHarness(opts) {
  const cfg = opts || {};
  let nextTimerId = 1;
  const timers = new Map();
  const sockets = [];
  const store = Object.assign({
    amap_origin: "http://ha1.local:8123",
    hassTokens: JSON.stringify({ access_token: "tok-direct-1" }),
  }, cfg.store || {});
  const listeners = {};
  const doc = {
    hidden: !!cfg.hidden,
    addEventListener: (ev, fn) => {
      if (!listeners[ev]) listeners[ev] = [];
      listeners[ev].push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter((f) => f !== fn);
    },
  };

  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.closedCount = 0;
      sockets.push(this);
    }
    send(data) {
      this.sent.push(JSON.parse(data));
    }
    close() {
      this.closedCount += 1;
      this.readyState = 3;
    }
  }

  let fetchCalls = 0;
  const sandbox = {
    localStorage: {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    },
    location: { origin: "http://ha1.local:8123" },
    document: doc,
    WebSocket: FakeWebSocket,
    fetch: () => {
      fetchCalls += 1;
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => '"etag-' + fetchCalls + '"' },
        json: () => Promise.resolve([]),
      });
    },
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout: (id) => {
      timers.delete(id);
    },
    Date,
    Math,
    JSON,
    Object,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    Promise,
    Error,
    parseInt,
    encodeURIComponent,
    module: { exports: null },
  };
  vm.runInNewContext(code, sandbox);
  const { DEFAULT, RestBridge } = sandbox.module.exports;

  const connCalls = [];
  const paintedEntities = [];
  let paintCalls = 0;
  let chipsCalls = 0;
  const core = {
    L: JSON.parse(JSON.stringify(DEFAULT)),
    states: {},
    mergeEntities: () => {},
    setBridge: () => {},
    setConn: (label, warn) => { connCalls.push({ label, warn: !!warn }); },
    setStates: (m) => { core.states = m; },
    paintEntity: (id) => { paintedEntities.push(id); },
    paintChips: () => { chipsCalls += 1; },
    paint: () => { paintCalls += 1; },
    toast: () => {},
  };

  function fireTimersByDelay(delay) {
    const entries = Array.from(timers.entries()).filter(([, t]) => t.delay === delay);
    for (const [id, t] of entries) {
      timers.delete(id);
      t.fn();
    }
    return entries.length;
  }

  return {
    RestBridge,
    DEFAULT,
    core,
    doc,
    listeners,
    store,
    timers,
    sockets,
    connCalls,
    paintedEntities,
    getPaintCalls: () => paintCalls,
    getChipsCalls: () => chipsCalls,
    fireTimersByDelay,
  };
}

(async () => {
  // 1. Slow handshake (>1200ms callWS miss): auth_ok recovers pullLayout() automatically
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._layoutPulled, false);
    assert.strictEqual(bridge._pullingLayout, true, "Initial connect should start pullLayout()");
    assert.strictEqual(h.sockets.length, 1);

    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();

    // Simulate slow auth handshake: 1200ms callWS wait timer expires before auth_ok arrives
    const fired = h.fireTimersByDelay(1200);
    assert.strictEqual(fired, 1, "1200ms callWS wait timer must fire");
    await flushMicrotasks();

    assert.strictEqual(bridge._pullingLayout, false, "Failed pullLayout must reset _pullingLayout");
    assert.strictEqual(bridge._layoutPulled, false, "Failed pullLayout must leave _layoutPulled false");
    assert.ok(/not connected/i.test(bridge._layoutErr || ""), "Expected websocket not connected error");
    assert.strictEqual(
      ws.sent.filter((m) => m.type === "lovelace/config").length,
      0,
      "No lovelace/config should be sent before auth completes"
    );

    // auth_ok finally arrives -> _onWsAuthed retries pullLayout() once
    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });
    const pulls = ws.sent.filter((m) => m.type === "lovelace/config");
    assert.strictEqual(pulls.length, 1, "auth_ok must retry stalled pullLayout() once");
    assert.strictEqual(bridge._pullingLayout, true);

    ws.onmessage({
      data: JSON.stringify({
        id: pulls[0].id,
        type: "result",
        success: true,
        result: makeLayoutCard(h.RestBridge, h.DEFAULT, "slow_room", "Slow Handshake Room"),
      }),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._layoutPulled, true, "Recovered pullLayout must mark _layoutPulled true");
    assert.strictEqual(bridge._pullingLayout, false);
    assert.strictEqual(h.core.L.rooms[0].id, "slow_room", "Recovered remote layout must be applied");
    assert.strictEqual(h.getPaintCalls(), 1);
  }

  // 1b. Fast handshake (<1200ms): _flushWsCallTimers sends queued pullLayout once without duplicate
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    assert.strictEqual(bridge._pullingLayout, true);
    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();
    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });

    const pulls = ws.sent.filter((m) => m.type === "lovelace/config");
    assert.strictEqual(pulls.length, 1, "Fast handshake must flush queued pullLayout without duplicating it");
  }

  // 2. Hidden boot followed by visibility resume: no wasted 1200ms churn while hidden, pulls on visible + auth
  {
    const h = makeHarness({ hidden: true });
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, true, "REST connect succeeds while hidden");
    assert.strictEqual(h.sockets.length, 0, "wsConnect must exit early while document.hidden is true");
    assert.strictEqual(bridge._pullingLayout, false, "pullLayout must exit early while document.hidden is true");
    assert.strictEqual(bridge._layoutPulled, false);
    assert.strictEqual(bridge._layoutErr, undefined, "Hidden boot must not record spurious _layoutErr");
    assert.strictEqual(h.timers.size, 0, "Hidden boot must not arm 1200ms callWS or poll timers");

    // Tab becomes visible -> _onVis reconnects WS and polls (recovered = false)
    h.doc.hidden = false;
    h.listeners.visibilitychange[0]();
    await flushMicrotasks();

    assert.strictEqual(h.sockets.length, 1, "Visibility resume must open WebSocket");
    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();
    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });

    const pulls = ws.sent.filter((m) => m.type === "lovelace/config");
    assert.strictEqual(pulls.length, 1, "Visibility resume auth_ok must trigger pullLayout()");

    ws.onmessage({
      data: JSON.stringify({
        id: pulls[0].id,
        type: "result",
        success: true,
        result: makeLayoutCard(h.RestBridge, h.DEFAULT, "vis_room", "Visibility Resume Room"),
      }),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._layoutPulled, true);
    assert.strictEqual(h.core.L.rooms[0].id, "vis_room");
  }

  // 3. Transient pullLayout failure retried on subsequent healthy poll while authenticated;
  //    auth_invalid stops retries
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    const ws = h.sockets[0];
    ws.readyState = 1;
    ws.onopen();
    ws.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });

    const firstPull = ws.sent.find((m) => m.type === "lovelace/config");
    assert.ok(firstPull);

    // Simulate transient HA error on lovelace/config
    ws.onmessage({
      data: JSON.stringify({
        id: firstPull.id,
        type: "result",
        success: false,
        error: { message: "transient lovelace error" },
      }),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._layoutPulled, false);
    assert.strictEqual(bridge._pullingLayout, false);

    // Routine healthy poll (wasConnected === true -> recovered === false) while WS is open & authed
    await bridge.poll();
    const pullsAfterPoll = ws.sent.filter((m) => m.type === "lovelace/config");
    assert.strictEqual(pullsAfterPoll.length, 2, "Healthy poll while WS authenticated must retry pullLayout()");

    ws.onmessage({
      data: JSON.stringify({
        id: pullsAfterPoll[1].id,
        type: "result",
        success: true,
        result: makeLayoutCard(h.RestBridge, h.DEFAULT, "poll_room", "Poll Retry Room"),
      }),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._layoutPulled, true);
    assert.strictEqual(h.core.L.rooms[0].id, "poll_room");

    // Further polls after _layoutPulled === true must NOT re-pull
    await bridge.poll();
    assert.strictEqual(
      ws.sent.filter((m) => m.type === "lovelace/config").length,
      2,
      "Completed layout pull must not be re-triggered on later polls"
    );

    // Guard check: pullLayout() must return early when _wsAuthFailed is true
    bridge._layoutPulled = false;
    bridge._wsAuthFailed = true;
    await bridge.pullLayout();
    assert.strictEqual(bridge._pullingLayout, false, "pullLayout must return early when _wsAuthFailed is true");
    assert.strictEqual(
      ws.sent.filter((m) => m.type === "lovelace/config").length,
      2,
      "pullLayout must not send lovelace/config when _wsAuthFailed is true"
    );
  }

  // 4. auth_not_required parity: subscribes to state_changed, clears degraded live chip,
  //    resets wsRetry, flushes queued callWS, triggers pullLayout(), and receives live events
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    await flushMicrotasks();

    const ws1 = h.sockets[0];
    ws1.readyState = 1;
    ws1.onopen();
    // Expire initial 1200ms pullLayout timer so _pullingLayout resets to false
    h.fireTimersByDelay(1200);
    await flushMicrotasks();
    assert.strictEqual(bridge._pullingLayout, false);
    assert.strictEqual(bridge._layoutPulled, false);

    // Simulate prior WS drop leaving degraded chip and non-zero wsRetry
    bridge.wsRetry = 4;
    h.core.setConn("live (websocket down, polling)", true);
    assert.strictEqual(h.connCalls[h.connCalls.length - 1].warn, true);

    // Queue an explicit callWS before auth_not_required to verify timer flush too
    const extraCallP = bridge.callWS("ping", {});
    ws1.onmessage({ data: JSON.stringify({ type: "auth_not_required" }) });

    assert.strictEqual(bridge.wsRetry, 0, "auth_not_required must reset wsRetry");
    assert.strictEqual(bridge._wsAuthed, true, "auth_not_required must set _wsAuthed");
    assert.strictEqual(bridge._wsAuthFailed, false);

    const subFrame = ws1.sent.find((m) => m.type === "subscribe_events" && m.event_type === "state_changed");
    assert.ok(subFrame, "auth_not_required must subscribe to state_changed events");

    const lastConn = h.connCalls[h.connCalls.length - 1];
    assert.strictEqual(lastConn.label, "live", "auth_not_required must restore live chip");
    assert.strictEqual(lastConn.warn, false, "auth_not_required must clear degraded warning flag");

    const pingFrame = ws1.sent.find((m) => m.type === "ping");
    assert.ok(pingFrame, "auth_not_required must flush queued _wsCallTimers");
    ws1.onmessage({ data: JSON.stringify({ id: pingFrame.id, type: "result", success: true, result: "pong" }) });
    assert.strictEqual(await extraCallP, "pong");

    const pullFrame = ws1.sent.find((m) => m.type === "lovelace/config");
    assert.ok(pullFrame, "auth_not_required must trigger stalled pullLayout()");
    ws1.onmessage({
      data: JSON.stringify({
        id: pullFrame.id,
        type: "result",
        success: true,
        result: makeLayoutCard(h.RestBridge, h.DEFAULT, "noauth_room", "No-Auth Room"),
      }),
    });
    await flushMicrotasks();
    assert.strictEqual(bridge._layoutPulled, true);
    assert.strictEqual(h.core.L.rooms[0].id, "noauth_room");

    // Verify state_changed events work under auth_not_required session
    const chipsBefore = h.getChipsCalls();
    ws1.onmessage({
      data: JSON.stringify({
        id: 1,
        type: "event",
        event: {
          event_type: "state_changed",
          data: {
            entity_id: "light.hall_h1",
            new_state: { entity_id: "light.hall_h1", state: "on", attributes: { brightness: 200 } },
          },
        },
      }),
    });
    assert.strictEqual(h.core.states["light.hall_h1"].state, "on");
    assert.deepStrictEqual(h.paintedEntities, ["light.hall_h1"]);
    assert.strictEqual(h.getChipsCalls(), chipsBefore + 1);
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
            f"RestBridge WS auth completion and layout recovery test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_poll_and_connect_watchdog_timeout_late_settlement_visibility_and_destroy(self):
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
    removeEventListener: (ev, fn) => {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter((f) => f !== fn);
    },
  };

  let nextTimerId = 1;
  const timers = new Map();
  const scheduledDelays = [];
  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    scheduledDelays.push(delay);
    return id;
  };
  const clearTimeoutMock = (id) => {
    timers.delete(id);
  };

  const fetchCalls = [];
  let fetchHandler = opts.fetchHandler || (() => new Promise(() => {}));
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
    setInterval: () => { throw new Error("setInterval not allowed"); },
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

  function fireTimersByDelay(targetDelay) {
    let fired = 0;
    for (const [id, entry] of Array.from(timers.entries())) {
      if (entry.delay === targetDelay) {
        timers.delete(id);
        entry.fn();
        fired += 1;
      }
    }
    return fired;
  }

  return {
    RestBridge,
    core,
    doc,
    listeners,
    timers,
    scheduledDelays,
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    connCalls,
    statesCalls,
    fireTimersByDelay,
  };
}

(async () => {
  // 1. Hung boot connect() in proxy mode: 10,000ms watchdog resets _polling, reports offline, schedules 2,000ms backoff, and recovers
  {
    let resolveBootHung = null;
    const h = makeHarness({
      fetchHandler: () => new Promise((resolve) => { resolveBootHung = resolve; }),
    });
    const bridge = new h.RestBridge(h.core);
    bridge.pullLayout = () => { bridge._layoutPulled = true; };

    assert.strictEqual(bridge._polling, true, "Boot connect must set _polling");
    assert.strictEqual(h.timers.size, 1, "Boot connect must arm 10000ms watchdog timer");
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 10000);

    // Fire 10,000ms watchdog
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge._polling, false, "Watchdog timeout must clear _polling");
    assert.strictEqual(bridge._pollWatchdog, null);
    assert.strictEqual(bridge.connected, false);
    assert.strictEqual(bridge.failCount, 1);
    assert.strictEqual(bridge.lastErrorStatus, 0);
    assert.strictEqual(h.connCalls[h.connCalls.length - 1].warn, true);
    assert.ok(/offline/i.test(h.connCalls[h.connCalls.length - 1].label));
    assert.strictEqual(h.timers.size, 1, "Watchdog timeout must schedule backoff poll timer");
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000);

    // Retry succeeds with fresh state & ETag
    h.setFetchHandler(() => Promise.resolve({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-fresh-boot"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 180 } }]),
    }));
    assert.strictEqual(h.fireTimersByDelay(2000), 1);
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge._etag, '"etag-fresh-boot"');
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on");
    assert.strictEqual(h.timers.size, 1, "Connected steady-state must have exactly one 20000ms timer");
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 20000);

    // Late resolution from the original hung boot fetch must be completely ignored
    const statesBeforeLate = h.statesCalls.length;
    const connBeforeLate = h.connCalls.length;
    resolveBootHung({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-stale-boot"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }]),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._etag, '"etag-fresh-boot"', "Late boot response must not overwrite _etag");
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on", "Late boot response must not mutate core.states");
    assert.strictEqual(h.statesCalls.length, statesBeforeLate);
    assert.strictEqual(h.connCalls.length, connBeforeLate);
    assert.strictEqual(h.timers.size, 1, "Late boot response must not schedule a duplicate timer");
  }

  // 2. Hung boot connect() in non-proxy mode: first timeout triggers autoAuth(), second timeout triggers _onPollFailure()
  {
    const h = makeHarness({
      store: {
        amap_origin: "http://ha.local:8123",
        hassTokens: JSON.stringify({ access_token: "initial-tok" }),
      },
      fetchHandler: () => new Promise(() => {}),
    });
    let autoAuthCalls = 0;
    const origAutoAuth = h.RestBridge.prototype.autoAuth;
    h.RestBridge.prototype.autoAuth = function() {
      autoAuthCalls += 1;
    };
    const bridge = new h.RestBridge(h.core);
    assert.strictEqual(bridge.isProxyBase(), false);
    assert.strictEqual(bridge._polling, true);
    assert.strictEqual(h.timers.size, 1);

    // 1st hung connect -> calls autoAuth() once
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(autoAuthCalls, 1, "First non-proxy connect timeout must fall back to autoAuth()");
    assert.strictEqual(bridge.autoTried, true);

    // 2nd hung connect (autoTried already true) -> _onPollFailure + 2000ms backoff
    bridge.connect();
    assert.strictEqual(bridge._polling, true);
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(autoAuthCalls, 1);
    assert.strictEqual(bridge.failCount, 1);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000);
    h.RestBridge.prototype.autoAuth = origAutoAuth;
  }

  // 3. Hung steady-state poll() + late 200, late 304, and late rejection settlement after timeout
  {
    const h = makeHarness({
      fetchHandler: () => Promise.resolve({
        ok: true,
        status: 200,
        headers: makeHeaders({ ETag: '"etag-init"' }),
        json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
      }),
    });
    const bridge = new h.RestBridge(h.core);
    bridge.pullLayout = () => { bridge._layoutPulled = true; };
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._etag, '"etag-init"');
    assert.strictEqual(h.timers.size, 1);

    // Next steady-state poll hangs
    let resolveHung200 = null;
    h.setFetchHandler(() => new Promise((resolve) => { resolveHung200 = resolve; }));
    assert.strictEqual(h.fireTimersByDelay(20000), 1);
    assert.strictEqual(bridge._polling, true);
    assert.strictEqual(h.timers.size, 1, "In-flight poll must have 10000ms watchdog armed");
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 10000);

    // Watchdog fires -> resets _polling, clears _etag, enters 2000ms backoff
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge.connected, false);
    assert.strictEqual(bridge._etag, null);
    assert.strictEqual(bridge.failCount, 1);
    assert.strictEqual(h.timers.size, 1);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000);

    // Another hung poll to test late rejection and late 304
    let rejectHung = null;
    h.setFetchHandler(() => new Promise((_, reject) => { rejectHung = reject; }));
    assert.strictEqual(h.fireTimersByDelay(2000), 1);
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge.failCount, 2);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 4000);

    let resolveHung304 = null;
    h.setFetchHandler(() => new Promise((resolve) => { resolveHung304 = resolve; }));
    assert.strictEqual(h.fireTimersByDelay(4000), 1);
    assert.strictEqual(h.fireTimersByDelay(10000), 1);
    assert.strictEqual(bridge.failCount, 3);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 8000);

    // Now recovery succeeds
    h.setFetchHandler(() => Promise.resolve({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-recovered"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 255 } }]),
    }));
    assert.strictEqual(h.fireTimersByDelay(8000), 1);
    await flushMicrotasks();
    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge.failCount, 0);
    assert.strictEqual(bridge._etag, '"etag-recovered"');
    assert.strictEqual(h.timers.size, 1);

    const statesCount = h.statesCalls.length;
    const connCount = h.connCalls.length;

    // Settle all three stale hung requests late
    resolveHung200({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-stale-200"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }]),
    });
    resolveHung304({
      ok: false,
      status: 304,
      headers: makeHeaders({ ETag: '"etag-stale-304"' }),
    });
    rejectHung(new Error("late network reset"));
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, true, "Late rejection must not disconnect live bridge");
    assert.strictEqual(bridge.failCount, 0, "Late rejection must not increment failCount");
    assert.strictEqual(bridge._etag, '"etag-recovered"', "Late 200/304 must not overwrite _etag");
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on", "Late 200 must not mutate core.states");
    assert.strictEqual(h.core.states["light.kitchen_ki1"].attributes.brightness, 255);
    assert.strictEqual(h.statesCalls.length, statesCount);
    assert.strictEqual(h.connCalls.length, connCount);
    assert.strictEqual(h.timers.size, 1, "Late settlements must not schedule duplicate timers");
  }

  // 4. Visibility hide during an active hung fetch leaves 0 pending timers and lets screen wake start a fresh poll
  {
    const h = makeHarness({
      fetchHandler: () => Promise.resolve({
        ok: true,
        status: 200,
        headers: makeHeaders({ ETag: '"etag-vis-1"' }),
        json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
      }),
    });
    const bridge = new h.RestBridge(h.core);
    bridge.pullLayout = () => { bridge._layoutPulled = true; };
    await flushMicrotasks();

    let resolveBeforeHide = null;
    h.setFetchHandler(() => new Promise((resolve) => { resolveBeforeHide = resolve; }));
    assert.strictEqual(h.fireTimersByDelay(20000), 1);
    assert.strictEqual(bridge._polling, true);
    assert.strictEqual(h.timers.size, 1, "Active poll has 10000ms watchdog timer");

    // Hide document while fetch is in flight
    h.doc.hidden = true;
    h.listeners.visibilitychange[0]();
    assert.strictEqual(h.timers.size, 0, "Hiding document during active fetch must leave 0 pending timers");
    assert.strictEqual(bridge._pollWatchdog, null);
    assert.strictEqual(bridge._polling, false, "Hiding document must release _polling lock");

    // Wake document -> must immediately start a fresh poll
    const callsBeforeWake = h.fetchCalls.length;
    h.setFetchHandler(() => Promise.resolve({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-vis-wake"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }]),
    }));
    h.doc.hidden = false;
    h.listeners.visibilitychange[0]();
    await flushMicrotasks();

    assert.strictEqual(h.fetchCalls.length, callsBeforeWake + 1, "Screen wake must start a fresh poll");
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge._etag, '"etag-vis-wake"');
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "off");
    assert.strictEqual(h.timers.size, 1);

    // Late settlement of pre-hide hung fetch must be ignored
    resolveBeforeHide({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-pre-hide-stale"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
    });
    await flushMicrotasks();
    assert.strictEqual(bridge._etag, '"etag-vis-wake"', "Pre-hide stale fetch must not overwrite _etag");
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "off", "Pre-hide stale fetch must not mutate states");
    assert.strictEqual(h.timers.size, 1);
  }

  // 5. destroy() during an active hung fetch clears watchdog, leaves 0 timers, and ignores late settlement
  {
    let resolveBeforeDestroy = null;
    const h = makeHarness({
      fetchHandler: () => new Promise((resolve) => { resolveBeforeDestroy = resolve; }),
    });
    const bridge = new h.RestBridge(h.core);
    assert.strictEqual(bridge._polling, true);
    assert.strictEqual(h.timers.size, 1, "Active connect has 10000ms watchdog timer");

    bridge.destroy();
    assert.strictEqual(bridge._destroyed, true);
    assert.strictEqual(bridge._polling, false, "destroy() must clear _polling");
    assert.strictEqual(bridge._pollWatchdog, null, "destroy() must clear _pollWatchdog");
    assert.strictEqual(h.timers.size, 0, "destroy() must leave 0 pending timers");

    const statesBefore = h.statesCalls.length;
    const connBefore = h.connCalls.length;
    resolveBeforeDestroy({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-after-destroy"' }),
      json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
    });
    await flushMicrotasks();

    assert.strictEqual(bridge._etag, null, "Late settlement after destroy() must not set _etag");
    assert.strictEqual(h.statesCalls.length, statesBefore, "Late settlement after destroy() must not call setStates");
    assert.strictEqual(h.connCalls.length, connBefore, "Late settlement after destroy() must not call setConn");
    assert.strictEqual(h.timers.size, 0, "Late settlement after destroy() must not schedule any timer");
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
            f"RestBridge poll watchdog Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )


    def test_auto_auth_backoff_retry_visibility_resume_and_destroy(self):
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

// Verify new/rewritten RestBridge methods are strictly Chrome 56 ES5
function sliceMethod(code, sig, nextSig) {
  const s = code.indexOf(sig);
  const e = code.indexOf(nextSig, s);
  assert(s > 0 && e > s, "Could not slice " + sig + " .. " + nextSig);
  return code.slice(s, e);
}
const es5Sections = [
  sliceMethod(restBridgeCode, "  clearAuthTimer() {", "  clearWsTimer() {"),
  sliceMethod(restBridgeCode, "  scheduleAutoAuth(delay) {", "  backoffDelay() {"),
  sliceMethod(restBridgeCode, "  autoAuth() {", "  async _makeHttpError("),
  sliceMethod(restBridgeCode, "  fetchStates(useEtag, reqGen) {", "  wsConnect() {"),
  sliceMethod(restBridgeCode, "  poll() {", "  refresh("),
];
for (const block of es5Sections) {
  assert(!/\b(let|const|async|await)\b/.test(block), "Block must be strict ES5 (no let/const/async/await):\n" + block);
  assert(!/=>/.test(block), "Block must not use arrow functions:\n" + block);
  assert(!block.includes("`"), "Block must not use template literals:\n" + block);
  assert(!block.includes(".finally("), "Block must not use .finally():\n" + block);
  assert(!block.includes("AbortController"), "Block must not use AbortController:\n" + block);
}

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({ amap_origin: "http://ha.local:8123" }, opts.store || {});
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
    removeEventListener: (ev, fn) => {
      const list = listeners[ev];
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
  };
  let nextTimerId = 1;
  const timers = new Map();
  const scheduledDelays = [];
  const fetchCalls = [];
  let fetchHandler = opts.fetchHandler || (() => Promise.reject(new Error("ECONNREFUSED")));

  const sandbox = {
    localStorage,
    document: doc,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch: (url, init) => {
      fetchCalls.push({ url, init });
      return fetchHandler(url, init);
    },
    WebSocket: class {
      close() {}
    },
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      scheduledDelays.push(delay);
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

  function fireNextTimer() {
    const first = timers.entries().next();
    assert(!first.done, "Expected pending timer");
    const [id, entry] = first.value;
    timers.delete(id);
    entry.fn();
    return entry.delay;
  }

  return {
    RestBridge,
    core,
    doc,
    store,
    listeners,
    timers,
    scheduledDelays,
    fetchCalls,
    connCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    fireNextTimer,
  };
}

(async () => {
  // 1. Failed autoAuth schedules exponential backoff (2s, 4s), clears _authTimer on hidden, recovers via autoAuth on visible
  {
    const h = makeHarness({
      fetchHandler: (url) => {
        if (url === "amap.session") {
          return Promise.resolve({ ok: false, status: 503, text: () => Promise.resolve("") });
        }
        return Promise.reject(new Error("unexpected url " + url));
      },
    });
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    assert.strictEqual(bridge.connected, false);
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(bridge.failCount, 1);
    assert.strictEqual(bridge.lastErrorStatus, 503);
    assert.ok(bridge._authTimer !== null, "Failed autoAuth must schedule _authTimer");
    assert.strictEqual(h.timers.size, 1);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 2000, "1st autoAuth failure -> 2000ms");
    assert.strictEqual(h.connCalls[h.connCalls.length - 1].warn, true);

    // 2nd failure (empty credential body) backs off to 4000ms
    h.setFetchHandler((url) => {
      if (url === "amap.session") {
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("   \n") });
      }
      return Promise.reject(new Error("unexpected url " + url));
    });
    h.fireNextTimer();
    await flushMicrotasks();
    assert.strictEqual(bridge.failCount, 2);
    assert.strictEqual(bridge.token, null);
    assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 4000, "2nd autoAuth failure -> 4000ms");
    assert.strictEqual(h.timers.size, 1);

    // Hiding document clears _authTimer
    h.doc.hidden = true;
    h.listeners.visibilitychange[0]();
    assert.strictEqual(bridge._authTimer, null, "Hiding document must clear _authTimer");
    assert.strictEqual(h.timers.size, 0, "No timers should remain while hidden");

    // scheduleAutoAuth while hidden must not create a timer
    bridge.scheduleAutoAuth(2000);
    assert.strictEqual(bridge._authTimer, null, "scheduleAutoAuth must skip timer while hidden");
    assert.strictEqual(h.timers.size, 0);

    // Returning to visible without a token calls autoAuth() (not poll()) and recovers
    const callsBeforeVis = h.fetchCalls.length;
    h.setFetchHandler((url) => {
      if (url === "amap.session") {
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("session-tok-1\n") });
      }
      if (url === "http://ha.local:8123/api/states") {
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: { get: (k) => (k.toLowerCase() === "etag" ? '"etag-recovered"' : null) },
          json: () => Promise.resolve([{ entity_id: "light.kitchen_ki1", state: "on", attributes: {} }]),
        });
      }
      return Promise.reject(new Error("unexpected url " + url));
    });
    h.doc.hidden = false;
    h.listeners.visibilitychange[0]();
    await flushMicrotasks();

    assert.strictEqual(h.fetchCalls[callsBeforeVis].url, "amap.session", "Visible resume without token must call autoAuth()");
    assert.strictEqual(bridge.token, "session-tok-1");
    assert.strictEqual(h.store.amap_token, "session-tok-1");
    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge.failCount, 0);
    assert.strictEqual(bridge._etag, '"etag-recovered"');
    assert.strictEqual(h.core.states["light.kitchen_ki1"].state, "on");
    assert.deepStrictEqual(h.connCalls[h.connCalls.length - 1], { label: "live", warn: false });
  }

  // 2. destroy() during in-flight autoAuth drops late resolution and rejection and schedules no timers
  {
    let resolveSession = null;
    const h = makeHarness({
      fetchHandler: () => new Promise((resolve) => { resolveSession = resolve; }),
    });
    const bridge = new h.RestBridge(h.core);
    const genBeforeDestroy = bridge._connGen;
    const connCallsBefore = h.connCalls.length;

    bridge.destroy();
    assert.strictEqual(bridge._destroyed, true);
    assert.ok(bridge._connGen > genBeforeDestroy, "destroy() must increment _connGen");
    assert.strictEqual(h.timers.size, 0);

    // Late resolution of amap.session must be ignored
    resolveSession({ ok: true, status: 200, text: () => Promise.resolve("late-token") });
    await flushMicrotasks();
    assert.strictEqual(bridge.token, null, "Destroyed bridge must ignore late autoAuth token");
    assert.strictEqual(bridge.connected, false);
    assert.strictEqual(h.connCalls.length, connCallsBefore, "Destroyed bridge must not update status chip");
    assert.strictEqual(h.timers.size, 0, "Destroyed bridge must not schedule any timers");
  }

  // 3. destroy() during in-flight autoAuth rejection drops error and schedules no retry timer
  {
    let rejectSession = null;
    const h = makeHarness({
      fetchHandler: () => new Promise((_, reject) => { rejectSession = reject; }),
    });
    const bridge = new h.RestBridge(h.core);
    const connCallsBefore = h.connCalls.length;

    bridge.destroy();
    rejectSession(new Error("network down"));
    await flushMicrotasks();
    assert.strictEqual(bridge.failCount, 0, "Destroyed bridge must ignore late autoAuth rejection");
    assert.strictEqual(h.connCalls.length, connCallsBefore);
    assert.strictEqual(h.timers.size, 0);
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
            f"RestBridge autoAuth backoff Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_conn_gen_guards_poll_connect_races_and_destroy(self):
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
    .then(() => new Promise((r) => setImmediate(r)))
    .then(() => new Promise((r) => setImmediate(r)));
}

function makeResp(status, etag, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (k.toLowerCase() === "etag" ? etag : null) },
    json: () => Promise.resolve(body),
  };
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({
    amap_origin: "http://ha1.local:8123",
    hassTokens: JSON.stringify({ access_token: "tok-1" }),
  }, opts.store || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  const doc = { hidden: false, addEventListener: () => {}, removeEventListener: () => {} };
  let nextTimerId = 1;
  const timers = new Map();
  const fetchCalls = [];
  let fetchHandler = opts.fetchHandler || (() => Promise.resolve(makeResp(200, '"etag-init"', [
    { entity_id: "light.a", state: "off", attributes: {} },
  ])));

  const sandbox = {
    localStorage,
    document: doc,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch: (url, init) => {
      fetchCalls.push({ url, init });
      return fetchHandler(url, init);
    },
    WebSocket: class {
      close() {}
    },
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
    core,
    timers,
    fetchCalls,
    connCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
  };
}

(async () => {
  // 1. Stale poll() resolving AFTER applySettings() -> connect() must NOT overwrite core.states or _etag
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();
    assert.strictEqual(bridge._etag, '"etag-init"');
    assert.strictEqual(h.core.states["light.a"].state, "off");

    let resolveStalePoll = null;
    let resolveNewConnect = null;
    h.setFetchHandler((url) => {
      if (url.indexOf("ha1.local") >= 0) {
        return new Promise((resolve) => { resolveStalePoll = resolve; });
      }
      return new Promise((resolve) => { resolveNewConnect = resolve; });
    });

    const stalePollP = bridge.poll();
    assert.strictEqual(bridge._polling, true);

    // Mark autoTried = true first to verify applySettings resets it
    bridge.autoTried = true;
    bridge.applySettings({ origin: "http://ha2.local:8123", token: "tok-2", bmode: "instant" });
    assert.strictEqual(bridge.autoTried, false, "applySettings must reset autoTried");
    assert.strictEqual(bridge._polling, true);

    // New connect resolves first with fresh state & ETag
    resolveNewConnect(makeResp(200, '"etag-ha2"', [
      { entity_id: "light.a", state: "on", attributes: { brightness: 255 } },
    ]));
    await flushMicrotasks();
    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge._etag, '"etag-ha2"');
    assert.strictEqual(h.core.states["light.a"].state, "on");

    // Stale poll from ha1 now resolves with old state & ETag -> must be completely ignored
    resolveStalePoll(makeResp(200, '"etag-ha1-stale"', [
      { entity_id: "light.a", state: "off", attributes: {} },
    ]));
    await stalePollP;
    await flushMicrotasks();
    assert.strictEqual(h.core.states["light.a"].state, "on", "Stale poll must not overwrite live core.states");
    assert.strictEqual(bridge._etag, '"etag-ha2"', "Stale poll must not overwrite or clear newer connection ETag");
  }

  // 2. Stale poll() rejecting WHILE newer connect() is in flight must NOT clear _polling or trigger _onPollFailure
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    let rejectStalePoll = null;
    let resolveNewConnect = null;
    let callIdx = 0;
    h.setFetchHandler(() => {
      callIdx += 1;
      if (callIdx === 1) {
        return new Promise((_, reject) => { rejectStalePoll = reject; });
      }
      return new Promise((resolve) => { resolveNewConnect = resolve; });
    });

    const stalePollP = bridge.poll();
    const newConnectP = bridge.connect();
    assert.strictEqual(bridge._polling, true);
    const connCallsAfterConnectStart = h.connCalls.length;

    rejectStalePoll(new Error("old origin ECONNRESET"));
    await stalePollP;
    await flushMicrotasks();

    assert.strictEqual(bridge._polling, true, "Stale poll rejection must NOT clear _polling owned by newer connect()");
    assert.strictEqual(bridge.failCount, 0, "Stale poll rejection must NOT increment failCount");
    assert.strictEqual(h.connCalls.length, connCallsAfterConnectStart, "Stale poll rejection must NOT update status chip");

    resolveNewConnect(makeResp(200, '"etag-fresh"', [
      { entity_id: "light.a", state: "on", attributes: {} },
    ]));
    await newConnectP;
    await flushMicrotasks();
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._etag, '"etag-fresh"');
  }

  // 3. Overlapping connect() calls: stale connect reject & stale connect resolve are both dropped
  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    let rejectConn1 = null;
    let resolveConn2 = null;
    let n = 0;
    h.setFetchHandler(() => {
      n += 1;
      if (n === 1) return new Promise((_, reject) => { rejectConn1 = reject; });
      return new Promise((resolve) => { resolveConn2 = resolve; });
    });

    const p1 = bridge.connect();
    const p2 = bridge.connect();
    assert.strictEqual(bridge._polling, true);

    const callsBeforeStaleReject = h.fetchCalls.length;
    rejectConn1(new Error("connect1 failed"));
    await p1;
    await flushMicrotasks();

    assert.strictEqual(bridge._polling, true, "Stale connect rejection must not clear _polling owned by connect2");
    assert.strictEqual(bridge.autoTried, false, "Stale connect rejection must not trigger autoAuth fallback");
    assert.strictEqual(h.fetchCalls.length, callsBeforeStaleReject, "Stale connect rejection must not fetch amap.session");
    assert.strictEqual(bridge.failCount, 0);

    resolveConn2(makeResp(200, '"etag-conn2"', [
      { entity_id: "light.a", state: "on", attributes: {} },
    ]));
    await p2;
    await flushMicrotasks();
    assert.strictEqual(bridge._polling, false);
    assert.strictEqual(bridge.connected, true);
    assert.strictEqual(bridge._etag, '"etag-conn2"');

    // Also test stale connect1 resolving AFTER connect2 already succeeded
    let resolveConnA = null;
    let resolveConnB = null;
    let m = 0;
    h.setFetchHandler(() => {
      m += 1;
      if (m === 1) return new Promise((resolve) => { resolveConnA = resolve; });
      return new Promise((resolve) => { resolveConnB = resolve; });
    });

    const pA = bridge.connect();
    const pB = bridge.connect();
    resolveConnB(makeResp(200, '"etag-B"', [{ entity_id: "light.a", state: "on", attributes: {} }]));
    await pB;
    await flushMicrotasks();
    assert.strictEqual(bridge._etag, '"etag-B"');
    assert.strictEqual(h.core.states["light.a"].state, "on");

    resolveConnA(makeResp(200, '"etag-A-stale"', [{ entity_id: "light.a", state: "off", attributes: {} }]));
    await pA;
    await flushMicrotasks();
    assert.strictEqual(bridge._etag, '"etag-B"', "Stale connect fulfillment must not clobber newer ETag");
    assert.strictEqual(h.core.states["light.a"].state, "on", "Stale connect fulfillment must not clobber newer states");
  }

  // 4. destroy() during in-flight connect() and poll() drops late settlements and schedules zero timers
  {
    let resolveConnect = null;
    const h = makeHarness({
      fetchHandler: () => new Promise((resolve) => { resolveConnect = resolve; }),
    });
    const bridge = new h.RestBridge(h.core);
    const connCallsBefore = h.connCalls.length;
    bridge.destroy();
    assert.strictEqual(bridge._polling, false);

    resolveConnect(makeResp(200, '"etag-after-destroy"', [{ entity_id: "light.a", state: "on", attributes: {} }]));
    await flushMicrotasks();
    assert.strictEqual(bridge.connected, false);
    assert.strictEqual(bridge._etag, null);
    assert.strictEqual(h.connCalls.length, connCallsBefore);
    assert.strictEqual(h.timers.size, 0);
  }

  {
    const h = makeHarness();
    const bridge = new h.RestBridge(h.core);
    bridge._layoutPulled = true;
    await flushMicrotasks();

    let rejectPoll = null;
    h.setFetchHandler(() => new Promise((_, reject) => { rejectPoll = reject; }));
    const pollP = bridge.poll();
    const connCallsBefore = h.connCalls.length;
    bridge.destroy();
    rejectPoll(new Error("poll aborted after destroy"));
    await pollP;
    await flushMicrotasks();

    assert.strictEqual(bridge.failCount, 0, "Destroyed bridge must drop late poll rejection");
    assert.strictEqual(h.connCalls.length, connCallsBefore);
    assert.strictEqual(h.timers.size, 0);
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
            f"RestBridge _connGen races Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
