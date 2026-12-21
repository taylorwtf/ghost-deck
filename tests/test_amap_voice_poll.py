import os
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")


class TestAmapVoicePolling(unittest.TestCase):
    def test_chrome56_compatibility_no_finally_or_abort_controller(self):
        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()
        start = src.index("voiceInit(")
        end = src.index("clock() {", start)
        voice_block = src[start:end]
        self.assertNotIn(".finally(", voice_block)
        self.assertNotIn("AbortController", voice_block)
        self.assertNotIn("setInterval(", voice_block)

    def test_voice_polling_visibility_inflight_backoff_recovery_and_dom_diff(self):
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

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeHarness(opts) {
  opts = opts || {};
  const store = { amap_voice: "http://127.0.0.1:8321" };
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };

  const listeners = {};
  const doc = {
    hidden: !!opts.initialHidden,
    createElement: (tag) => ({ tagName: tag.toUpperCase() }),
  };
  if (!opts.noAddEventListener) {
    doc.addEventListener = (ev, fn) => {
      (listeners[ev] = listeners[ev] || []).push(fn);
    };
  }

  let nextTimerId = 1;
  const timers = new Map();
  const scheduledDelays = [];
  let clearedTimers = 0;
  let setIntervalCalls = 0;

  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    scheduledDelays.push(delay);
    return id;
  };
  const clearTimeoutMock = (id) => {
    if (timers.has(id)) {
      timers.delete(id);
      clearedTimers += 1;
    }
  };
  const setIntervalMock = () => {
    setIntervalCalls += 1;
    return 9999;
  };

  const fetchCalls = [];
  let fetchHandler = () => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "idle", reply: "" }),
  });

  const fetchMock = (url, init) => {
    fetchCalls.push({ url, init });
    return fetchHandler(url, init);
  };

  const sandbox = {
    localStorage,
    document: doc,
    fetch: fetchMock,
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: setIntervalMock,
    clearInterval: () => {},
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(mapCoreCode, sandbox);
  const MapCore = sandbox.module.exports;

  // Build instrumented #bHermes button stub
  const domStats = {
    classRemoveCalls: 0,
    classAddCalls: 0,
    htxWrites: 0,
    htxQueries: 0,
  };
  const classes = new Set();
  const hico = { textContent: "", appendChild: () => {} };
  let htxValue = "";
  const htx = {
    get textContent() { return htxValue; },
    set textContent(v) {
      domStats.htxWrites += 1;
      htxValue = String(v);
    },
  };
  const btn = {
    onclick: null,
    classList: {
      remove: (...args) => {
        domStats.classRemoveCalls += 1;
        args.forEach((c) => classes.delete(c));
      },
      add: (...args) => {
        domStats.classAddCalls += 1;
        args.forEach((c) => classes.add(c));
      },
      contains: (c) => classes.has(c),
    },
    querySelector: (sel) => {
      if (sel === ".hico") return hico;
      if (sel === ".htx") {
        domStats.htxQueries += 1;
        return htx;
      }
      return null;
    },
  };

  const toasts = [];
  const core = Object.create(MapCore.prototype);
  core.el = (sel) => (sel === "#bHermes" ? btn : null);
  core.toast = (msg) => toasts.push(msg);

  function fireNextTimer() {
    const first = timers.entries().next();
    assert(!first.done, "Expected a pending timer to fire");
    const [id, entry] = first.value;
    timers.delete(id);
    entry.fn();
    return entry.delay;
  }

  return {
    core,
    btn,
    htx,
    classes,
    doc,
    listeners,
    timers,
    scheduledDelays,
    getClearedTimers: () => clearedTimers,
    getSetIntervalCalls: () => setIntervalCalls,
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    domStats,
    toasts,
    fireNextTimer,
  };
}

(async () => {
  // 1. Initial boot schedules 1500ms timeout (no setInterval) and paints initial offline/idle state
  const h = makeHarness();
  h.core.voiceInit();
  assert.strictEqual(h.getSetIntervalCalls(), 0, "voiceInit must not use setInterval");
  assert.strictEqual(h.scheduledDelays.length, 1);
  assert.strictEqual(h.scheduledDelays[0], 1500);
  assert.strictEqual(h.core._vRendered, null, "_vRendered must initialize to null");
  assert.strictEqual(h.listeners.visibilitychange.length, 1, "Must bind one visibilitychange listener");

  // First poll returns offline via network error -> MUST still paint initial offline state
  h.setFetchHandler(() => Promise.reject(new Error("ECONNREFUSED")));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, 1);
  assert.strictEqual(h.core._voicePolling, false);
  assert.strictEqual(h.core._voiceFails, 1);
  assert.strictEqual(h.core._vState, "offline");
  assert.strictEqual(h.core._vRendered, "offline");
  assert.strictEqual(h.htx.textContent, "OFFLINE");
  assert.ok(h.classes.has("st-offline"));
  assert.strictEqual(h.domStats.classRemoveCalls, 1);
  assert.strictEqual(h.domStats.classAddCalls, 1);
  assert.strictEqual(h.domStats.htxWrites, 1);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 3000, "1st fail -> 3000ms backoff");

  // 2. Exponential backoff on network errors and non-OK HTTP responses + zero steady-state DOM mutations
  // 2nd fail via HTTP 503 non-OK response
  h.setFetchHandler(() => Promise.resolve({
    ok: false,
    status: 503,
    json: () => Promise.resolve({ state: "idle" }),
  }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.core._voiceFails, 2);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 6000, "2nd fail -> 6000ms backoff");
  // Steady-state offline must NOT write DOM again
  assert.strictEqual(h.domStats.classRemoveCalls, 1, "Unchanged offline must skip classList.remove");
  assert.strictEqual(h.domStats.classAddCalls, 1, "Unchanged offline must skip classList.add");
  assert.strictEqual(h.domStats.htxWrites, 1, "Unchanged offline must skip .htx.textContent write");

  // Continue failing through backoff schedule: 12s, 24s, 48s, 60s, 60s
  const expectedDelays = [12000, 24000, 48000, 60000, 60000];
  h.setFetchHandler(() => Promise.reject(new Error("offline")));
  for (const expected of expectedDelays) {
    h.fireNextTimer();
    await flushMicrotasks();
    assert.strictEqual(
      h.scheduledDelays[h.scheduledDelays.length - 1],
      expected,
      "Expected backoff delay " + expected
    );
  }
  assert.strictEqual(h.core._voiceFails, 7);
  assert.strictEqual(h.domStats.htxWrites, 1, "Repeated offline failures must keep 0 additional DOM writes");

  // 3. #bHermes click recovery resets _voiceFails and polls immediately after POST /hold
  const callsBeforeClick = h.fetchCalls.length;
  h.setFetchHandler((url, init) => {
    if (url.endsWith("/hold")) {
      assert.strictEqual(init.method, "POST");
      assert.deepStrictEqual(JSON.parse(init.body), { on: true });
      return Promise.resolve({ ok: true, status: 200 });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "listening", reply: "" }),
    });
  });
  h.btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsBeforeClick + 2, "Click must POST /hold then poll /status");
  assert.ok(h.fetchCalls[callsBeforeClick].url.endsWith("/hold"));
  assert.ok(h.fetchCalls[callsBeforeClick + 1].url.endsWith("/status"));
  assert.strictEqual(h.core._voiceFails, 0, "Successful poll after click must keep _voiceFails at 0");
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 1500, "Success must reset poll interval to 1500ms");
  assert.strictEqual(h.htx.textContent, "LISTENING");
  assert.ok(h.classes.has("st-listening"));
  assert.strictEqual(h.domStats.htxWrites, 2, "Transition offline -> listening writes DOM once");

  // 4. Unchanged online state skips DOM writes, but new reply still shows toast
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "idle", reply: "Lights are on" }),
  }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.htx.textContent, "HERMES");
  assert.strictEqual(h.domStats.htxWrites, 3);
  assert.deepStrictEqual(h.toasts, ["HERMES: Lights are on"]);

  // Same state ("idle"), NEW reply -> 0 DOM mutations, 1 new toast
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "idle", reply: "Thermostat set to 70" }),
  }));
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.domStats.classRemoveCalls, 3, "Unchanged idle must skip classList.remove");
  assert.strictEqual(h.domStats.classAddCalls, 3, "Unchanged idle must skip classList.add");
  assert.strictEqual(h.domStats.htxWrites, 3, "Unchanged idle must skip .htx.textContent write");
  assert.deepStrictEqual(h.toasts, ["HERMES: Lights are on", "HERMES: Thermostat set to 70"]);

  // Same state ("idle"), SAME reply -> 0 DOM mutations, 0 new toasts
  h.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(h.domStats.htxWrites, 3);
  assert.strictEqual(h.toasts.length, 2);

  // 5. In-flight deduplication: overlapping voicePoll() calls do not queue concurrent fetches
  let resolveSlowFetch = null;
  const callsBeforeSlow = h.fetchCalls.length;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveSlowFetch = () => resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  }));
  h.core.voicePoll();
  assert.strictEqual(h.core._voicePolling, true);
  h.core.voicePoll();
  h.core.voicePoll();
  assert.strictEqual(h.fetchCalls.length, callsBeforeSlow + 1, "Overlapping voicePoll must be skipped");
  resolveSlowFetch();
  await flushMicrotasks();
  assert.strictEqual(h.core._voicePolling, false, "_voicePolling must clear after fetch settles");

  // 6. Visibility pausing: hidden clears timer and blocks voicePoll; visible polls immediately
  assert.strictEqual(h.timers.size, 1, "Expected 1 active timer before hiding");
  h.doc.hidden = true;
  h.listeners.visibilitychange[0]();
  assert.strictEqual(h.timers.size, 0, "visibilitychange to hidden must clear pending timer");
  const callsWhileHidden = h.fetchCalls.length;
  h.core.voicePoll();
  assert.strictEqual(h.fetchCalls.length, callsWhileHidden, "voicePoll must skip fetch while hidden");

  // Returning to visible triggers immediate poll
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "idle", reply: "" }),
  }));
  h.doc.hidden = false;
  h.listeners.visibilitychange[0]();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsWhileHidden + 1, "visibilitychange to visible must poll immediately");
  assert.strictEqual(h.timers.size, 1, "Poll after becoming visible must reschedule timer");

  // If document becomes hidden while a fetch is in flight, completion must NOT schedule a new timer
  let resolveDuringHide = null;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveDuringHide = () => resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  }));
  h.fireNextTimer();
  assert.strictEqual(h.core._voicePolling, true);
  h.doc.hidden = true;
  h.listeners.visibilitychange[0]();
  resolveDuringHide();
  await flushMicrotasks();
  assert.strictEqual(h.core._voicePolling, false);
  assert.strictEqual(h.timers.size, 0, "Settling fetch while hidden must not schedule a new timer");

  // 7. Click recovery still triggers poll even if /hold POST rejects
  h.doc.hidden = false;
  h.core._voiceFails = 5;
  const callsBeforeRejectHold = h.fetchCalls.length;
  h.setFetchHandler((url) => {
    if (url.endsWith("/hold")) return Promise.reject(new Error("hold failed"));
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  });
  h.btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsBeforeRejectHold + 2);
  assert.strictEqual(h.core._voiceFails, 0);

  // 8. Headless guard: voiceInit works when document.addEventListener is absent
  const headless = makeHarness({ noAddEventListener: true, initialHidden: false });
  headless.core.voiceInit();
  assert.strictEqual(headless.timers.size, 1);
  headless.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(headless.fetchCalls.length, 1);
  assert.strictEqual(headless.htx.textContent, "HERMES");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Voice polling Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_lovelace_voice_init_url_validation_and_hold_hardening(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const mapStart = src.indexOf("class MapCore {");
const mapEnd = src.indexOf("class RestBridge {");
assert(mapStart > 0 && mapEnd > mapStart, "Could not locate MapCore class");
const cardStart = src.indexOf("class ApartmentMapCard extends HTMLElement {");
const cardEnd = src.indexOf('const TAG = "apartment-map-card";');
assert(cardStart > 0 && cardEnd > cardStart, "Could not locate ApartmentMapCard class");

const mapCoreCode = src.slice(mapStart, mapEnd) + "\nmodule.exports = MapCore;";
const cardCode = src.slice(cardStart, cardEnd) + "\nmodule.exports = ApartmentMapCard;";

const DEFAULT_VOICE_URL = "http://172.20.10.5:8321";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeButton() {
  const classes = new Set();
  const hico = { textContent: "", appendChild: () => {} };
  const htx = { textContent: "" };
  return {
    onclick: null,
    classList: {
      remove: (...args) => args.forEach((c) => classes.delete(c)),
      add: (...args) => args.forEach((c) => classes.add(c)),
      contains: (c) => classes.has(c),
    },
    querySelector: (sel) => {
      if (sel === ".hico") return hico;
      if (sel === ".htx") return htx;
      return null;
    },
  };
}

function makeEnv(initialStore) {
  const store = Object.assign({}, initialStore || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  const listeners = {};
  const doc = {
    hidden: false,
    createElement: (tag) => ({ tagName: tag.toUpperCase() }),
    addEventListener: (ev, fn) => {
      (listeners[ev] = listeners[ev] || []).push(fn);
    },
  };

  let nextTimerId = 1;
  const timers = new Map();
  const scheduledDelays = [];
  let clearedTimers = 0;

  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    scheduledDelays.push(delay);
    return id;
  };
  const clearTimeoutMock = (id) => {
    if (timers.has(id)) {
      timers.delete(id);
      clearedTimers += 1;
    }
  };

  const fetchCalls = [];
  let fetchHandler = () => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "idle", reply: "" }),
  });
  const fetchMock = (url, init) => {
    fetchCalls.push({ url, init });
    return fetchHandler(url, init);
  };

  const mapSandbox = {
    localStorage,
    document: doc,
    fetch: fetchMock,
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: () => { throw new Error("setInterval not allowed"); },
    clearInterval: () => {},
    safeImageUrl: () => null,
    module: { exports: null },
  };
  vm.runInNewContext(mapCoreCode, mapSandbox);
  const RealMapCore = mapSandbox.module.exports;

  let voiceInitCalls = 0;
  const createdCores = [];
  function StubMapCore(host, opts) {
    this.host = host;
    this.opts = opts;
    this._btn = makeButton();
    this.el = (sel) => (sel === "#bHermes" ? this._btn : null);
    this.toast = () => {};
    this.setBridge = (b) => { this.ha = b; };
    this.setStates = () => {};
    createdCores.push(this);
  }
  StubMapCore.prototype = Object.create(RealMapCore.prototype);
  StubMapCore.prototype.constructor = StubMapCore;
  StubMapCore.prototype.voiceInit = function (voiceUrl) {
    voiceInitCalls += 1;
    return RealMapCore.prototype.voiceInit.call(this, voiceUrl);
  };

  class MockHTMLElement {
    constructor() {
      this.style = {};
    }
  }
  class MockHassBridge {
    constructor(core, card) {
      this.core = core;
      this.card = card;
    }
  }

  const cardSandbox = {
    HTMLElement: MockHTMLElement,
    history: { state: null },
    MapCore: StubMapCore,
    HassBridge: MockHassBridge,
    module: { exports: null },
  };
  vm.runInNewContext(cardCode, cardSandbox);
  const ApartmentMapCard = cardSandbox.module.exports;

  function fireNextTimer() {
    const first = timers.entries().next();
    assert(!first.done, "Expected a pending timer");
    const [id, entry] = first.value;
    timers.delete(id);
    entry.fn();
    return entry.delay;
  }

  return {
    RealMapCore,
    ApartmentMapCard,
    store,
    listeners,
    timers,
    scheduledDelays,
    getClearedTimers: () => clearedTimers,
    getVoiceInitCalls: () => voiceInitCalls,
    createdCores,
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    fireNextTimer,
  };
}

(async () => {
  // 1. voiceUrl validation, trimming, trailing slash stripping, and fallback
  const env = makeEnv({ amap_voice: "  http://127.0.0.1:8321///  " });
  const core = Object.create(env.RealMapCore.prototype);
  const btn = makeButton();
  core.el = (sel) => (sel === "#bHermes" ? btn : null);
  core.toast = () => {};

  // Falls back to normalized localStorage.amap_voice when override is omitted
  core.voiceInit();
  assert.strictEqual(core.voiceUrl, "http://127.0.0.1:8321");

  // Accepts valid https:// override with whitespace and trailing slashes
  core.voiceInit("  https://voice.example.com:8443/hermes///  ");
  assert.strictEqual(core.voiceUrl, "https://voice.example.com:8443/hermes");

  // Rejects invalid overrides and falls back to default (not localStorage)
  const invalidUrls = [
    "javascript:alert(1)",
    "  JaVaScRiPt:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "ftp://10.0.0.1:8321",
    "//evil.example/voice",
    "/relative/path",
    "http://",
    "https:///",
    "http://127.0.0.1:8321\nX-Injected: 1",
    "http://127.0.0.1:8321\x00",
    "",
    "   ",
    123,
  ];
  for (const bad of invalidUrls) {
    core.voiceInit(bad);
    assert.strictEqual(
      core.voiceUrl,
      DEFAULT_VOICE_URL,
      "Invalid voiceUrl override must fall back to default: " + JSON.stringify(bad)
    );
  }

  // Rejects invalid localStorage.amap_voice values and falls back to default
  for (const bad of ["javascript:alert(1)", "", "   ", "http://", "http://10.0.0.1\r\n"]) {
    env.store.amap_voice = bad;
    core.voiceInit();
    assert.strictEqual(
      core.voiceUrl,
      DEFAULT_VOICE_URL,
      "Invalid localStorage amap_voice must fall back to default: " + JSON.stringify(bad)
    );
  }

  // 2. /hold Content-Type header and in-flight click deduplication (resolve + reject)
  core.voiceInit("http://10.0.0.5:8321/");
  assert.strictEqual(core.voiceUrl, "http://10.0.0.5:8321");
  assert.strictEqual(core._voiceHolding, false);

  let resolveHold = null;
  const callsBeforeHold = env.fetchCalls.length;
  env.setFetchHandler((url, init) => {
    if (url.endsWith("/hold")) {
      return new Promise((resolve) => {
        resolveHold = () => resolve({ ok: true, status: 200 });
      });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "listening", reply: "" }),
    });
  });

  // First click starts POST /hold; duplicate clicks while in flight are ignored
  btn.onclick();
  assert.strictEqual(core._voiceHolding, true);
  btn.onclick();
  btn.onclick();
  assert.strictEqual(
    env.fetchCalls.length,
    callsBeforeHold + 1,
    "Duplicate clicks while /hold is in flight must be ignored"
  );
  const holdCall = env.fetchCalls[callsBeforeHold];
  assert.strictEqual(holdCall.url, "http://10.0.0.5:8321/hold");
  assert.strictEqual(holdCall.init.method, "POST");
  assert.deepStrictEqual(Object.assign({}, holdCall.init.headers), { "Content-Type": "application/json" });
  assert.deepStrictEqual(JSON.parse(holdCall.init.body), { on: true });

  // Resolve /hold -> clears _voiceHolding and polls /status
  resolveHold();
  await flushMicrotasks();
  assert.strictEqual(core._voiceHolding, false, "_voiceHolding must clear after /hold resolves");
  assert.strictEqual(env.fetchCalls.length, callsBeforeHold + 2);
  assert.strictEqual(env.fetchCalls[callsBeforeHold + 1].url, "http://10.0.0.5:8321/status");

  // Rejected /hold must also clear _voiceHolding so subsequent clicks are not stuck
  let rejectHold = null;
  const callsBeforeReject = env.fetchCalls.length;
  env.setFetchHandler((url) => {
    if (url.endsWith("/hold")) {
      return new Promise((_, reject) => {
        rejectHold = () => reject(new Error("network down"));
      });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  });

  btn.onclick();
  assert.strictEqual(core._voiceHolding, true);
  btn.onclick();
  assert.strictEqual(env.fetchCalls.length, callsBeforeReject + 1);
  rejectHold();
  await flushMicrotasks();
  assert.strictEqual(core._voiceHolding, false, "_voiceHolding must clear after /hold rejects");
  assert.strictEqual(env.fetchCalls.length, callsBeforeReject + 2);

  // Subsequent click after rejection must work again
  env.setFetchHandler((url) => {
    if (url.endsWith("/hold")) return Promise.resolve({ ok: true, status: 200 });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  });
  const callsBeforeRetry = env.fetchCalls.length;
  btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(core._voiceHolding, false);
  assert.strictEqual(env.fetchCalls.length, callsBeforeRetry + 2);
  assert.strictEqual(env.fetchCalls[callsBeforeRetry].url, "http://10.0.0.5:8321/hold");

  // 3. ApartmentMapCard.setConfig voice initialization and backoff preservation
  const cardEnv = makeEnv({ amap_voice: "http://127.0.0.1:9999/" });
  const card = new cardEnv.ApartmentMapCard();
  card.setConfig({ voice_url: "http://10.0.0.9:8321/" });

  assert.strictEqual(cardEnv.createdCores.length, 1);
  assert.strictEqual(cardEnv.getVoiceInitCalls(), 1, "First setConfig must call voiceInit");
  assert.strictEqual(card.core.voiceUrl, "http://10.0.0.9:8321");
  assert.strictEqual(cardEnv.listeners.visibilitychange.length, 1);
  assert.strictEqual(cardEnv.timers.size, 1);
  assert.strictEqual(cardEnv.scheduledDelays[0], 1500);

  // Simulate active backoff state (2 failures -> 6000ms timer)
  cardEnv.setFetchHandler(() => Promise.reject(new Error("offline")));
  cardEnv.fireNextTimer();
  await flushMicrotasks();
  cardEnv.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(card.core._voiceFails, 2);
  const activeTimerBefore = card.core._voiceTimer;
  const clearedBefore = cardEnv.getClearedTimers();

  // Repeated setConfig with UNCHANGED voice_url must preserve backoff & timers & single listener
  card.setConfig({ voice_url: "http://10.0.0.9:8321/", kiosk: true });
  assert.strictEqual(cardEnv.getVoiceInitCalls(), 1, "Unchanged voice_url must not re-call voiceInit");
  assert.strictEqual(card.core._voiceFails, 2, "Active backoff count must stay intact");
  assert.strictEqual(card.core._voiceTimer, activeTimerBefore, "Active timer must not be reset");
  assert.strictEqual(cardEnv.getClearedTimers(), clearedBefore);
  assert.strictEqual(cardEnv.listeners.visibilitychange.length, 1, "Must not bind duplicate visibilitychange listener");

  // setConfig with CHANGED voice_url must re-invoke voiceInit without duplicating listeners
  card.setConfig({ voice_url: "https://hermes.local:8443/v1///" });
  assert.strictEqual(cardEnv.getVoiceInitCalls(), 2, "Changed voice_url must re-invoke voiceInit");
  assert.strictEqual(card.core.voiceUrl, "https://hermes.local:8443/v1");
  assert.strictEqual(card.core._voiceFails, 0, "Changed voice_url resets backoff");
  assert.strictEqual(cardEnv.listeners.visibilitychange.length, 1, "Still only 1 visibilitychange listener");
  assert.strictEqual(cardEnv.scheduledDelays[cardEnv.scheduledDelays.length - 1], 1500);

  // Invalid config.voice_url falls back to default
  card.setConfig({ voice_url: "javascript:alert(1)" });
  assert.strictEqual(cardEnv.getVoiceInitCalls(), 3);
  assert.strictEqual(card.core.voiceUrl, DEFAULT_VOICE_URL);

  // Fresh card without config.voice_url uses normalized localStorage.amap_voice
  const card2 = new cardEnv.ApartmentMapCard();
  card2.setConfig({});
  assert.strictEqual(card2.core.voiceUrl, "http://127.0.0.1:9999");
  // Repeated setConfig({}) without voice_url does not re-call voiceInit
  const callsAfterCard2 = cardEnv.getVoiceInitCalls();
  card2.setConfig({ dashboard: "home" });
  assert.strictEqual(cardEnv.getVoiceInitCalls(), callsAfterCard2);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, AMAP_JS],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Lovelace voice init / hold hardening Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_zero_steady_state_tray_observer_mutations_in_chromium(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        with open(AMAP_JS, "r", encoding="utf-8") as f:
            amap_src = f.read()

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route(
                    "http://127.0.0.1/test-voice",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body=(
                            "<!doctype html><html><body>"
                            '<div id="test-root" style="position:fixed;inset:0"></div>'
                            "</body></html>"
                        ),
                    ),
                )
                page.goto("http://127.0.0.1/test-voice")
                page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                result = page.evaluate(
                    """async () => {
                      const root = document.getElementById("test-root");
                      let nextPayload = { ok: true, state: "idle", reply: "" };
                      let fetchCount = 0;
                      window.fetch = (url) => {
                        fetchCount += 1;
                        if (!nextPayload.ok) {
                          return Promise.reject(new Error("offline"));
                        }
                        const snap = Object.assign({}, nextPayload);
                        return Promise.resolve({
                          ok: true,
                          status: 200,
                          json: () => Promise.resolve({ state: snap.state, reply: snap.reply }),
                        });
                      };

                      const core = new window.__MapCore(root, { kiosk: true });
                      const toasts = [];
                      core.toast = (msg) => toasts.push(msg);
                      core.voiceInit();

                      const flush = () => new Promise((r) => setTimeout(r, 15));

                      // First poll paints initial "idle"
                      core.voicePoll();
                      await flush();
                      const initialLabel = core.el("#bHermes .htx").textContent;
                      const initialHasIdle = core.el("#bHermes").classList.contains("st-idle");

                      // Attach MutationObserver matching trayObserver in deck/map_es56.html
                      let rootChildListMutations = 0;
                      let btnAttrMutations = 0;
                      const moRoot = new MutationObserver((recs) => {
                        rootChildListMutations += recs.length;
                      });
                      moRoot.observe(root, { childList: true, subtree: true });
                      const moBtn = new MutationObserver((recs) => {
                        btnAttrMutations += recs.length;
                      });
                      moBtn.observe(core.el("#bHermes"), { attributes: true, childList: true, subtree: true });

                      // 10 steady-state polls with unchanged "idle" state
                      for (let i = 0; i < 10; i++) {
                        core.voicePoll();
                        await flush();
                      }
                      const steadyRootMutations = rootChildListMutations;
                      const steadyBtnMutations = btnAttrMutations;

                      // Same state ("idle") with a new reply -> still 0 button mutations, 1 toast
                      nextPayload = { ok: true, state: "idle", reply: "Front door locked" };
                      core.voicePoll();
                      await flush();
                      const afterReplyBtnMutations = btnAttrMutations;

                      // State change ("idle" -> "listening") -> updates DOM
                      nextPayload = { ok: true, state: "listening", reply: "Front door locked" };
                      core.voicePoll();
                      await flush();
                      const listeningLabel = core.el("#bHermes .htx").textContent;
                      const hasListening = core.el("#bHermes").classList.contains("st-listening");
                      const afterTransitionBtnMutations = btnAttrMutations;

                      moRoot.disconnect();
                      moBtn.disconnect();
                      if (core._voiceTimer) clearTimeout(core._voiceTimer);

                      return {
                        fetchCount,
                        initialLabel,
                        initialHasIdle,
                        steadyRootMutations,
                        steadyBtnMutations,
                        afterReplyBtnMutations,
                        toasts,
                        listeningLabel,
                        hasListening,
                        afterTransitionBtnMutations,
                      };
                    }"""
                )

                self.assertEqual(result["initialLabel"], "HERMES")
                self.assertTrue(result["initialHasIdle"])
                self.assertEqual(
                    result["steadyRootMutations"],
                    0,
                    f"Expected 0 root childList mutations in steady state, got {result}",
                )
                self.assertEqual(
                    result["steadyBtnMutations"],
                    0,
                    f"Expected 0 #bHermes mutations in steady state, got {result}",
                )
                self.assertEqual(result["afterReplyBtnMutations"], 0)
                self.assertEqual(result["toasts"], ["HERMES: Front door locked"])
                self.assertEqual(result["listeningLabel"], "LISTENING")
                self.assertTrue(result["hasListening"])
                self.assertGreater(result["afterTransitionBtnMutations"], 0)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
