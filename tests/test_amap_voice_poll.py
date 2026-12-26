import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)
import deck_server  # noqa: E402


class TestAmapVoicePolling(unittest.TestCase):
    def test_no_banned_ips_or_hardcoded_voice_default_in_source(self):
        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("172.20.10.5", src)
        self.assertNotIn("192.168.0.127", src)
        self.assertIn('placeholder="/ham (deck proxy) or https://ha.local:8123"', src)

    def test_chrome56_compatibility_no_finally_or_abort_controller(self):
        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()
        start = src.index("voiceInit() {")
        end = src.index("clock() {", start)
        voice_block = src[start:end]
        self.assertNotIn(".finally(", voice_block)
        self.assertNotIn("AbortController", voice_block)
        self.assertNotIn("setInterval(", voice_block)
        self.assertNotIn("?.", voice_block)
        self.assertNotIn("172.20.10.5", src)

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
  const store = {};
  if (Object.prototype.hasOwnProperty.call(opts, "amapVoice")) {
    if (opts.amapVoice !== null && opts.amapVoice !== undefined) {
      store.amap_voice = opts.amapVoice;
    }
  } else {
    store.amap_voice = "http://127.0.0.1:8321";
  }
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
    hico,
    htx,
    classes,
    localStorage,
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

  // 9. Opt-in default: unset amap_voice schedules 0 timers, makes 0 fetches, paints offline, keeps .hico
  const unset = makeHarness({ amapVoice: null });
  unset.core.voiceInit();
  assert.strictEqual(unset.core.voiceUrl, "");
  assert.strictEqual(unset.timers.size, 0, "Unset amap_voice must schedule 0 timers");
  assert.strictEqual(unset.scheduledDelays.length, 0);
  assert.strictEqual(unset.fetchCalls.length, 0, "Unset amap_voice must trigger 0 fetches");
  assert.strictEqual(unset.htx.textContent, "OFFLINE");
  assert.ok(unset.classes.has("st-offline"));
  assert.strictEqual(unset.hico.textContent, "\u25C7");
  unset.btn.onclick();
  assert.strictEqual(unset.fetchCalls.length, 0, "Click with unset amap_voice must trigger 0 fetches");
  assert.strictEqual(unset.toasts.length, 1, "Click with unset amap_voice must show config toast");
  unset.core.voiceSchedule(1500);
  unset.core.voicePoll();
  assert.strictEqual(unset.timers.size, 0, "voiceSchedule/voicePoll must no-op when voiceUrl is empty");
  assert.strictEqual(unset.fetchCalls.length, 0);

  // 10. Whitespace-only amap_voice behaves as unset
  const wsOnly = makeHarness({ amapVoice: "   \t\n  " });
  wsOnly.core.voiceInit();
  assert.strictEqual(wsOnly.core.voiceUrl, "");
  assert.strictEqual(wsOnly.timers.size, 0);
  assert.strictEqual(wsOnly.fetchCalls.length, 0);
  assert.strictEqual(wsOnly.htx.textContent, "OFFLINE");
  assert.ok(wsOnly.classes.has("st-offline"));
  wsOnly.btn.onclick();
  assert.strictEqual(wsOnly.fetchCalls.length, 0, "Click with whitespace-only amap_voice must trigger 0 fetches");
  assert.strictEqual(wsOnly.toasts.length, 1, "Click with whitespace-only amap_voice must show config toast");

  // 11. Trailing slashes & surrounding whitespace are stripped before building /status and /hold URLs
  const trimmed = makeHarness({ amapVoice: "  http://127.0.0.1:8321///  " });
  trimmed.core.voiceInit();
  assert.strictEqual(trimmed.core.voiceUrl, "http://127.0.0.1:8321");
  trimmed.fireNextTimer();
  await flushMicrotasks();
  assert.strictEqual(trimmed.fetchCalls[0].url, "http://127.0.0.1:8321/status");
  trimmed.btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(trimmed.fetchCalls[1].url, "http://127.0.0.1:8321/hold");

  // 12. Re-running voiceInit() after clearing amap_voice cancels pending timer, disables fetch on click, ignores visibilitychange
  assert.strictEqual(trimmed.timers.size, 1, "Expected pending timer before disabling voice");
  const fetchesBeforeDisable = trimmed.fetchCalls.length;
  const toastsBeforeDisable = trimmed.toasts.length;
  trimmed.localStorage.removeItem("amap_voice");
  trimmed.core.voiceInit();
  assert.strictEqual(trimmed.core.voiceUrl, "");
  assert.strictEqual(trimmed.timers.size, 0, "Re-running voiceInit after clear must cancel pending timer");
  assert.strictEqual(trimmed.htx.textContent, "OFFLINE");
  assert.ok(trimmed.classes.has("st-offline"));
  trimmed.btn.onclick();
  assert.strictEqual(trimmed.fetchCalls.length, fetchesBeforeDisable, "Click after clearing amap_voice must not fetch");
  assert.strictEqual(trimmed.toasts.length, toastsBeforeDisable + 1, "Click after clearing amap_voice must show config toast");
  trimmed.doc.hidden = true;
  trimmed.listeners.visibilitychange[0]();
  trimmed.doc.hidden = false;
  trimmed.listeners.visibilitychange[0]();
  trimmed.core.voicePoll();
  trimmed.core.voiceSchedule(1500);
  assert.strictEqual(trimmed.fetchCalls.length, fetchesBeforeDisable, "Disabled voice must not poll on visibilitychange");
  assert.strictEqual(trimmed.timers.size, 0, "Disabled voice must not reschedule timer");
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

    def test_voice_poll_watchdog_generation_guard_and_state_whitelist(self):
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

function makeHarness() {
  const store = { amap_voice: "http://127.0.0.1:8321" };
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
  let fetchHandler = () => new Promise(() => {});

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
    setInterval: () => { throw new Error("setInterval must not be called"); },
    clearInterval: () => {},
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(mapCoreCode, sandbox);
  const MapCore = sandbox.module.exports;

  const classes = new Set();
  const hico = { textContent: "", appendChild: () => {} };
  const htx = { textContent: "" };
  const btn = {
    onclick: null,
    classList: {
      remove: (...args) => {
        args.forEach((c) => classes.delete(c));
      },
      add: (...args) => {
        args.forEach((c) => {
          if (!c || /\s/.test(c)) {
            const err = new Error("The token provided ('" + c + "') contains HTML space characters, which are not valid in tokens.");
            err.name = "InvalidCharacterError";
            throw err;
          }
          classes.add(c);
        });
      },
      contains: (c) => classes.has(c),
    },
    querySelector: (sel) => {
      if (sel === ".hico") return hico;
      if (sel === ".htx") return htx;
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
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    toasts,
    fireNextTimer,
  };
}

(async () => {
  // 1. Never-settling /status fetch triggers 5000ms watchdog, clears _voicePolling, paints offline, schedules backoff
  const h = makeHarness();
  h.core.voiceInit();
  assert.strictEqual(h.core._voiceWatchdog, null);
  assert.ok(h.core._voicePollGen >= 1);

  let resolveHung1 = null;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveHung1 = resolve;
  }));
  const initDelay = h.fireNextTimer();
  assert.strictEqual(initDelay, 1500);
  assert.strictEqual(h.core._voicePolling, true);
  assert.strictEqual(h.timers.size, 1, "Watchdog timer must be armed during in-flight fetch");
  assert.ok(h.core._voiceWatchdog !== null);

  const watchdogDelay = h.fireNextTimer();
  assert.strictEqual(watchdogDelay, 5000, "Watchdog timeout should be 5000ms");
  assert.strictEqual(h.core._voiceWatchdog, null, "Watchdog handle must be cleared on timeout");
  assert.strictEqual(h.core._voicePolling, false, "_voicePolling must be cleared on watchdog timeout");
  assert.strictEqual(h.core._voiceFails, 1, "_voiceFails must increment on watchdog timeout");
  assert.strictEqual(h.core._vState, "offline");
  assert.strictEqual(h.htx.textContent, "OFFLINE");
  assert.ok(h.classes.has("st-offline"));
  assert.strictEqual(h.timers.size, 1, "Backoff timer must be scheduled after watchdog timeout");
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 3000, "1st watchdog fail -> 3000ms backoff");

  // 2. Late response from timed-out generation is ignored and does not overwrite newer state or schedule extra timers
  // Start a newer poll that stays in flight while the stale poll resolves
  let resolveNewPoll = null;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveNewPoll = resolve;
  }));
  const backoffDelay = h.fireNextTimer();
  assert.strictEqual(backoffDelay, 3000);
  assert.strictEqual(h.core._voicePolling, true);
  const activeWatchdogId = h.core._voiceWatchdog;
  assert.ok(activeWatchdogId !== null);
  const timersCountBeforeStale = h.timers.size;

  // Stale generation resolves with "speaking" and a toast reply — must be completely ignored
  resolveHung1({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "speaking", reply: "stale reply" }),
  });
  await flushMicrotasks();
  assert.strictEqual(h.core._voicePolling, true, "Stale resolve must not clear active _voicePolling");
  assert.strictEqual(h.core._voiceWatchdog, activeWatchdogId, "Stale resolve must not clear active _voiceWatchdog");
  assert.strictEqual(h.core._vState, "offline", "Stale resolve must not overwrite state");
  assert.strictEqual(h.toasts.length, 0, "Stale resolve must not emit toast");
  assert.strictEqual(h.timers.size, timersCountBeforeStale, "Stale resolve must not schedule extra timers");

  // Newer poll now resolves with "listening"
  resolveNewPoll({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "listening", reply: "" }),
  });
  await flushMicrotasks();
  assert.strictEqual(h.core._voicePolling, false);
  assert.strictEqual(h.core._voiceWatchdog, null);
  assert.strictEqual(h.core._voiceFails, 0);
  assert.strictEqual(h.core._vState, "listening");
  assert.strictEqual(h.htx.textContent, "LISTENING");
  assert.strictEqual(h.timers.size, 1);
  assert.strictEqual(h.scheduledDelays[h.scheduledDelays.length - 1], 1500);

  // Also verify late rejection from a timed-out generation is ignored
  let rejectHung = null;
  h.setFetchHandler(() => new Promise((_, reject) => {
    rejectHung = reject;
  }));
  h.fireNextTimer();
  assert.strictEqual(h.core._voicePolling, true);
  assert.strictEqual(h.fireNextTimer(), 5000); // watchdog fires
  assert.strictEqual(h.core._voiceFails, 1);

  // Recover via #bHermes click after hung fetch timed out
  const callsBeforeClick = h.fetchCalls.length;
  h.setFetchHandler((url) => {
    if (url.endsWith("/hold")) return Promise.resolve({ ok: true, status: 200 });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "idle", reply: "" }),
    });
  });
  h.btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsBeforeClick + 2, "#bHermes click must POST /hold and poll /status");
  assert.strictEqual(h.core._voiceFails, 0);
  assert.strictEqual(h.core._vState, "idle");
  assert.strictEqual(h.htx.textContent, "HERMES");

  // Now reject the old hung fetch — must not corrupt recovered "idle" state or bump _voiceFails
  rejectHung(new Error("late network abort"));
  await flushMicrotasks();
  assert.strictEqual(h.core._voiceFails, 0, "Late rejection must not increment _voiceFails");
  assert.strictEqual(h.core._vState, "idle", "Late rejection must not overwrite recovered state");
  assert.strictEqual(h.timers.size, 1, "Late rejection must not schedule extra timers");

  // 3. visibilitychange hidden while fetch is hung clears all timers and allows immediate resume on visible
  let resolveHungDuringHide = null;
  h.setFetchHandler(() => new Promise((resolve) => {
    resolveHungDuringHide = resolve;
  }));
  h.fireNextTimer(); // starts fetch + watchdog
  assert.strictEqual(h.core._voicePolling, true);
  assert.strictEqual(h.timers.size, 1);

  h.doc.hidden = true;
  h.listeners.visibilitychange[0]();
  assert.strictEqual(h.timers.size, 0, "Hiding during hung fetch must leave zero active timers");
  assert.strictEqual(h.core._voiceWatchdog, null, "Hiding must clear _voiceWatchdog");
  assert.strictEqual(h.core._voicePolling, false, "Hiding must clear _voicePolling");

  // Becoming visible again immediately starts a fresh poll even though old fetch never settled
  const callsBeforeResume = h.fetchCalls.length;
  h.setFetchHandler(() => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "thinking", reply: "" }),
  }));
  h.doc.hidden = false;
  h.listeners.visibilitychange[0]();
  await flushMicrotasks();
  assert.strictEqual(h.fetchCalls.length, callsBeforeResume + 1, "Visible resume must poll immediately after hung fetch");
  assert.strictEqual(h.core._vState, "thinking");
  assert.strictEqual(h.htx.textContent, "THINKING");

  // Old hung fetch from before hide resolves late -> ignored
  resolveHungDuringHide({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ state: "offline", reply: "ghost" }),
  });
  await flushMicrotasks();
  assert.strictEqual(h.core._vState, "thinking", "Stale pre-hide fetch must not overwrite post-resume state");
  assert.strictEqual(h.toasts.length, 0);

  // 4. voiceState whitelist: whitespace, unknown, prototype keys, and non-strings fall back to "offline" without throwing
  const invalidStates = ["busy now", "idle listening", "unknown", "toString", "constructor", "__proto__", "", null, undefined, 123, {}];
  for (const bad of invalidStates) {
    h.core.voiceState(h.btn, bad, null);
    assert.strictEqual(h.core._vState, "offline", "Invalid state " + String(bad) + " must fall back to offline");
    assert.strictEqual(h.htx.textContent, "OFFLINE");
    assert.ok(h.classes.has("st-offline"));
  }

  // Known valid states still paint accurately
  const expectedLabels = {
    idle: "HERMES",
    listening: "LISTENING",
    transcribing: "HEARING",
    thinking: "THINKING",
    speaking: "SPEAKING",
    offline: "OFFLINE",
  };
  for (const st of Object.keys(expectedLabels)) {
    h.core.voiceState(h.btn, st, null);
    assert.strictEqual(h.core._vState, st);
    assert.strictEqual(h.htx.textContent, expectedLabels[st]);
    assert.ok(h.classes.has("st-" + st));
  }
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
            f"Voice watchdog/whitelist Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_voice_url_default_settings_validation_destroy_and_card_lifecycle(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const mapStart = src.indexOf("class MapCore {");
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
const cardStart = src.indexOf("class ApartmentMapCard extends HTMLElement {");
const tagStart = src.indexOf('const TAG = "apartment-map-card";');
assert(mapStart > 0 && rbStart > mapStart && hbStart > rbStart && cardStart > hbStart && tagStart > cardStart);

const code =
  src.slice(mapStart, rbStart) +
  "\n" +
  src.slice(rbStart, hbStart) +
  "\n" +
  src.slice(cardStart, tagStart) +
  "\nmodule.exports = { MapCore, RestBridge, ApartmentMapCard };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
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
    removeEventListener: (ev, fn) => {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter((f) => f !== fn);
    },
  };

  let nextTimerId = 1;
  const timeouts = new Map();
  const intervals = new Map();
  const clearedIntervals = [];

  const setTimeoutMock = (fn, delay) => {
    const id = nextTimerId++;
    timeouts.set(id, { fn, delay });
    return id;
  };
  const clearTimeoutMock = (id) => {
    timeouts.delete(id);
  };
  const setIntervalMock = (fn, delay) => {
    const id = nextTimerId++;
    intervals.set(id, { fn, delay });
    return id;
  };
  const clearIntervalMock = (id) => {
    if (intervals.has(id)) {
      intervals.delete(id);
      clearedIntervals.push(id);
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

  class HTMLElement {}

  const sandbox = {
    HTMLElement,
    localStorage,
    document: doc,
    location: { origin: "http://127.0.0.1:8400" },
    history: { state: null },
    fetch: fetchMock,
    setTimeout: setTimeoutMock,
    clearTimeout: clearTimeoutMock,
    setInterval: setIntervalMock,
    clearInterval: clearIntervalMock,
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(code, sandbox);
  const { MapCore, RestBridge, ApartmentMapCard } = sandbox.module.exports;

  const classes = new Set();
  const hico = { textContent: "", appendChild: () => {} };
  const htx = { textContent: "" };
  const btn = {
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

  const toasts = [];
  const core = Object.create(MapCore.prototype);
  core._destroyed = false;
  core._clockTimer = null;
  core._idleTimer = null;
  core._keyBound = false;
  core._onKeyDown = null;
  core._voiceTimer = null;
  core._voiceVisBound = false;
  core._onVoiceVis = null;
  core._voiceGen = 0;
  core._voiceInited = false;
  core.states = {};
  core.wrap = { classList: { toggle: () => {} }, contains: () => false };
  core.root = { isConnected: true };
  core.clock = () => {};
  core.el = (sel) => (sel === "#bHermes" ? btn : null);
  core.toast = (msg, warn) => toasts.push({ msg, warn: !!warn });

  function fireNextTimeout() {
    const first = timeouts.entries().next();
    assert(!first.done, "Expected a pending timeout");
    const [id, entry] = first.value;
    timeouts.delete(id);
    entry.fn();
    return entry.delay;
  }

  return {
    MapCore,
    RestBridge,
    ApartmentMapCard,
    core,
    store,
    btn,
    htx,
    classes,
    doc,
    listeners,
    timeouts,
    intervals,
    clearedIntervals,
    fetchCalls,
    setFetchHandler: (fn) => { fetchHandler = fn; },
    toasts,
    fireNextTimeout,
  };
}

(async () => {
  // 1. Unset amap_voice defaults to "" -> offline, 0 timers, 0 visibility listeners, click toasts without fetch
  const e1 = makeEnv({});
  e1.core.voiceInit();
  assert.strictEqual(e1.core.voiceUrl, "");
  assert.strictEqual(e1.core._vState, "offline");
  assert.strictEqual(e1.htx.textContent, "OFFLINE");
  assert.ok(e1.classes.has("st-offline"));
  assert.strictEqual(e1.timeouts.size, 0, "Empty voiceUrl must not schedule timers");
  assert.strictEqual((e1.listeners.visibilitychange || []).length, 0, "Empty voiceUrl must not bind visibilitychange");
  assert.strictEqual(e1.fetchCalls.length, 0);
  e1.btn.onclick();
  await flushMicrotasks();
  assert.strictEqual(e1.fetchCalls.length, 0, "Click with empty voiceUrl must not call fetch");
  assert.strictEqual(e1.toasts.length, 1, "Click with empty voiceUrl must show toast");

  // 2. Non-http(s) values are rejected in voiceInit() and RestBridge.applySettings()
  for (const bad of ["javascript:alert(1)", "ftp://127.0.0.1:8321", "127.0.0.1:8321", "http://", "https:///"]) {
    const eb = makeEnv({ amap_voice: bad });
    eb.core.voiceInit();
    assert.strictEqual(eb.core.voiceUrl, "", "Must reject invalid voiceUrl: " + bad);
    assert.strictEqual(eb.timeouts.size, 0);
    assert.strictEqual(eb.fetchCalls.length, 0);
  }

  // 3. Whitespace trimming and trailing-slash stripping
  const e3 = makeEnv({ amap_voice: "  https://voice.local:8321///  " });
  e3.core.voiceInit();
  assert.strictEqual(e3.core.voiceUrl, "https://voice.local:8321");
  assert.strictEqual(e3.timeouts.size, 1);
  e3.fireNextTimeout();
  await flushMicrotasks();
  assert.strictEqual(e3.fetchCalls[0].url, "https://voice.local:8321/status");

  // 4. RestBridge.settings() and applySettings() save, reject invalid, reload voiceInit, and clear
  const e4 = makeEnv({});
  const rb = Object.create(e4.RestBridge.prototype);
  rb.core = e4.core;
  rb.base = "http://127.0.0.1:8400";
  rb.connected = false;
  rb.connect = () => {};

  assert.strictEqual(rb.settings().voiceUrl, "");
  // Reject invalid scheme before storing
  rb.applySettings({ token: "", origin: "", bmode: "instant", voiceUrl: "ftp://bad.host:8321" });
  assert.strictEqual(e4.store.amap_voice, undefined, "Invalid voiceUrl must not be stored");
  assert.strictEqual(e4.core.voiceUrl, "");
  assert.ok(e4.toasts.some((t) => t.warn), "Invalid voiceUrl must toast warning");

  // Save valid URL -> normalizes, stores, and starts polling via voiceInit()
  rb.applySettings({ token: "", origin: "", bmode: "instant", voiceUrl: "  http://127.0.0.1:8321/  " });
  assert.strictEqual(e4.store.amap_voice, "http://127.0.0.1:8321");
  assert.strictEqual(rb.settings().voiceUrl, "http://127.0.0.1:8321");
  assert.strictEqual(e4.core.voiceUrl, "http://127.0.0.1:8321");
  assert.strictEqual(e4.timeouts.size, 1);
  assert.strictEqual((e4.listeners.visibilitychange || []).length, 1);

  // Clear voiceUrl -> removes amap_voice, stops timer, removes listener, marks offline
  rb.applySettings({ token: "", origin: "", bmode: "instant", voiceUrl: "" });
  assert.strictEqual(e4.store.amap_voice, undefined);
  assert.strictEqual(e4.core.voiceUrl, "");
  assert.strictEqual(e4.timeouts.size, 0, "Clearing voiceUrl must stop active timer");
  assert.strictEqual((e4.listeners.visibilitychange || []).length, 0, "Clearing voiceUrl must remove visibilitychange listener");
  assert.strictEqual(e4.htx.textContent, "OFFLINE");

  // 5. MapCore.destroy() clears voiceTimer, clock/idle intervals, visibilitychange and keydown listeners
  const e5 = makeEnv({ amap_voice: "http://127.0.0.1:8321" });
  e5.core._startTimers();
  e5.core._bindKeydown();
  e5.core.voiceInit();
  assert.strictEqual(e5.intervals.size, 2, "Clock and idle intervals must be tracked");
  assert.strictEqual(e5.timeouts.size, 1, "Voice timer must be scheduled");
  assert.strictEqual((e5.listeners.visibilitychange || []).length, 1);
  assert.strictEqual((e5.listeners.keydown || []).length, 1);

  e5.core.destroy();
  assert.strictEqual(e5.core._destroyed, true);
  assert.strictEqual(e5.timeouts.size, 0, "destroy() must clear _voiceTimer");
  assert.strictEqual(e5.intervals.size, 0, "destroy() must clear clock and idle intervals");
  assert.strictEqual(e5.clearedIntervals.length, 2);
  assert.strictEqual((e5.listeners.visibilitychange || []).length, 0, "destroy() must remove visibilitychange");
  assert.strictEqual((e5.listeners.keydown || []).length, 0, "destroy() must remove keydown");

  // 6. Post-destroy fetch settlement (both resolve and reject) does not reschedule timers or update DOM
  for (const shouldReject of [false, true]) {
    const e6 = makeEnv({ amap_voice: "http://127.0.0.1:8321" });
    e6.core.voiceInit();
    let settle = null;
    e6.setFetchHandler(() => new Promise((resolve, reject) => {
      settle = shouldReject
        ? () => reject(new Error("late network error"))
        : () => resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve({ state: "listening", reply: "Late reply" }),
          });
    }));
    e6.fireNextTimeout();
    assert.strictEqual(e6.core._voicePolling, true);
    e6.core.destroy();
    const labelBefore = e6.htx.textContent;
    settle();
    await flushMicrotasks();
    assert.strictEqual(e6.timeouts.size, 0, "Post-destroy fetch settlement must not schedule timers");
    assert.strictEqual(e6.htx.textContent, labelBefore, "Post-destroy fetch settlement must not update DOM");
    assert.strictEqual(e6.toasts.length, 0, "Post-destroy fetch settlement must not toast");
  }

  // 7. ApartmentMapCard disconnectedCallback -> connectedCallback remount clears _destroyed without duplicating listeners
  const e7 = makeEnv({ amap_voice: "http://127.0.0.1:8321" });
  const card = new e7.ApartmentMapCard();
  card.core = e7.core;
  e7.core._startTimers();
  e7.core._bindKeydown();
  e7.core.voiceInit();

  // Initial connectedCallback while already active must not duplicate listeners or intervals
  card.connectedCallback();
  assert.strictEqual((e7.listeners.visibilitychange || []).length, 1);
  assert.strictEqual((e7.listeners.keydown || []).length, 1);
  assert.strictEqual(e7.intervals.size, 2);

  // Unmount
  card.disconnectedCallback();
  assert.strictEqual(e7.core._destroyed, true);
  assert.strictEqual((e7.listeners.visibilitychange || []).length, 0);
  assert.strictEqual((e7.listeners.keydown || []).length, 0);
  assert.strictEqual(e7.intervals.size, 0);
  assert.strictEqual(e7.timeouts.size, 0);

  // Remount same DOM node
  card.connectedCallback();
  assert.strictEqual(e7.core._destroyed, false);
  assert.strictEqual((e7.listeners.visibilitychange || []).length, 1, "Remount must restore single visibilitychange listener");
  assert.strictEqual((e7.listeners.keydown || []).length, 1, "Remount must restore single keydown listener");
  assert.strictEqual(e7.intervals.size, 2, "Remount must restore clock and idle intervals");
  assert.strictEqual(e7.timeouts.size, 1, "Remount must restart voice polling");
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
            f"Voice URL/lifecycle Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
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

                      localStorage.setItem("amap_voice", "http://127.0.0.1:8321");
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

    def test_missing_map_core_returns_404_without_remote_fallback(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_core_")
        missing_path = os.path.join(tmpdir, "missing_amap_es56.js")
        token = "test-map-core-token-0123456789abcdef"

        orig_map_core = deck_server.MAP_CORE
        orig_auth_token = deck_server.AUTH_TOKEN
        deck_server.MAP_CORE = missing_path
        deck_server.AUTH_TOKEN = token

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("remote fallback must not run")) as mock_urlopen:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/map/apartment-map.js", headers={"Authorization": f"Bearer {token}"})
                resp = conn.getresponse()
                status = resp.status
                body = resp.read()
                conn.close()

                self.assertEqual(status, 404)
                self.assertEqual(body, b"apartment-map.js not found")
                self.assertNotIn(missing_path.encode(), body)
                mock_urlopen.assert_not_called()
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.MAP_CORE = orig_map_core
            deck_server.AUTH_TOKEN = orig_auth_token
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
