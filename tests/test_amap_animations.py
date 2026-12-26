import os
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AMAP_JS = os.path.join(REPO_ROOT, "deck", "amap_es56.js")


class TestAmapAnimations(unittest.TestCase):
    def test_chrome56_syntax_compliance_for_animations_and_lifecycle(self):
        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        lifecycle_start = src.index("destroy() {")
        lifecycle_end = src.index("wake() {", lifecycle_start)
        lifecycle_block = src[lifecycle_start:lifecycle_end]

        cap_start = src.index("modes(e) {")
        cap_end = src.index("hsOf(e) {", cap_start)
        cap_block = src[cap_start:cap_end]

        anim_start = src.index("startAnim(e, id, off, silent) {")
        anim_end = src.index("refreshAnimChips() {", anim_start)
        anim_block = src[anim_start:anim_end]

        for label, block in (
            ("lifecycle", lifecycle_block),
            ("capability", cap_block),
            ("animation", anim_block),
        ):
            self.assertNotIn("?.", block, f"{label} block must not use optional chaining")
            self.assertNotIn("??", block, f"{label} block must not use nullish coalescing")
            self.assertNotIn(".finally(", block, f"{label} block must not use Promise.prototype.finally")
            self.assertNotIn("AbortController", block, f"{label} block must not use AbortController")

        node = shutil.which("node")
        if node:
            proc = subprocess.run(
                [node, "--check", AMAP_JS],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed:\n{proc.stdout}\n{proc.stderr}",
            )

    def test_animation_gating_offline_hidden_pause_and_teardown_lifecycle(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const animHelpersStart = src.indexOf("function hueLerp(a, b, f) {");
const rbStart = src.indexOf("class RestBridge {");
const cardStart = src.indexOf("class ApartmentMapCard extends HTMLElement {");
const tagStart = src.indexOf('const TAG = "apartment-map-card";');
assert(
  animHelpersStart > 0 && rbStart > animHelpersStart && cardStart > rbStart && tagStart > cardStart,
  "Could not locate MapCore / ApartmentMapCard boundaries"
);

const code =
  src.slice(animHelpersStart, rbStart) +
  "\n" +
  src.slice(cardStart, tagStart) +
  "\nmodule.exports = { MapCore, ApartmentMapCard, ANIMS };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({}, opts.initialStore || {});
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
  const intervals = new Map();
  const clearedIntervals = [];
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

  class HTMLElement {}

  const sandbox = {
    HTMLElement,
    KNOWN: {},
    localStorage,
    document: doc,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: setIntervalMock,
    clearInterval: clearIntervalMock,
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(code, sandbox);
  const { MapCore, ApartmentMapCard, ANIMS } = sandbox.module.exports;

  const serviceCalls = [];
  let serviceHandler = () => Promise.resolve();
  const ha = {
    connected: opts.connected !== undefined ? !!opts.connected : true,
    lastError: "",
    callService: (dom, svc, data) => {
      serviceCalls.push({ dom, svc, data: JSON.parse(JSON.stringify(data)) });
      return serviceHandler(dom, svc, data);
    },
  };

  const toasts = [];
  const core = Object.create(MapCore.prototype);
  core._destroyed = false;
  core._clockTimer = null;
  core._idleTimer = null;
  core._keyBound = false;
  core._onKeyDown = null;
  core._voiceInited = false;
  core._animsPending = true;
  core.anims = new Map();
  core.states = Object.assign({}, opts.states || {});
  core.statesLoaded = opts.statesLoaded !== undefined ? !!opts.statesLoaded : true;
  core.ha = ha;
  core.wrap = { classList: { toggle: () => {} }, contains: () => false };
  core.root = { isConnected: true };
  core.el = () => null;
  core.clock = () => {};
  core.paintEntity = () => {};
  core.paintTray = () => {};
  core.paintChips = () => {};
  core.refreshAnimChips = () => {};
  core.toast = (msg, bad) => toasts.push({ msg, bad: !!bad });

  function tickAllIntervals() {
    const entries = Array.from(intervals.values());
    for (const entry of entries) {
      entry.fn();
    }
  }

  return {
    MapCore,
    ApartmentMapCard,
    ANIMS,
    core,
    ha,
    store,
    doc,
    intervals,
    clearedIntervals,
    serviceCalls,
    toasts,
    setServiceHandler: (fn) => { serviceHandler = fn; },
    tickAllIntervals,
  };
}

(async () => {
  // 1. canDim(), animSectionHtml(), and startAnim() gating for switch.*, onoff-only, and dimmable lights
  const h1 = makeHarness({
    states: {
      "switch.kitchen_kettle": {
        state: "on",
        attributes: { friendly_name: "Kitchen Kettle", brightness: 200, supported_color_modes: ["brightness"] },
      },
      "light.relay_onoff": {
        state: "on",
        attributes: { friendly_name: "Relay Light", supported_color_modes: ["onoff"] },
      },
      "light.unknown_mode": {
        state: "on",
        attributes: { friendly_name: "Unknown Mode", supported_color_modes: ["unknown"] },
      },
      "light.onoff_and_unknown": {
        state: "on",
        attributes: { friendly_name: "OnOff Unknown", supported_color_modes: ["onoff", "unknown"] },
      },
      "light.dimmable_white": {
        state: "on",
        attributes: { friendly_name: "Desk Lamp", supported_color_modes: ["brightness"] },
      },
      "light.color_bulb": {
        state: "on",
        attributes: { friendly_name: "Color Bulb", supported_color_modes: ["hs", "color_temp"] },
      },
      "light.legacy_dim": {
        state: "on",
        attributes: { friendly_name: "Legacy Dim", brightness: 120 },
      },
      "light.legacy_zero": {
        state: "on",
        attributes: { friendly_name: "Legacy Zero", brightness: 0 },
      },
      "light.legacy_nodim": {
        state: "on",
        attributes: { friendly_name: "Legacy NoDim" },
      },
    },
  });

  // canDim truth table
  assert.strictEqual(h1.core.canDim("switch.kitchen_kettle"), false, "switch.* must never be dimmable");
  assert.strictEqual(h1.core.canDim("light.relay_onoff"), false, "onoff-only light must not be dimmable");
  assert.strictEqual(h1.core.canDim("light.unknown_mode"), false, "unknown-only light must not be dimmable");
  assert.strictEqual(h1.core.canDim("light.onoff_and_unknown"), false, "onoff+unknown light must not be dimmable");
  assert.strictEqual(h1.core.canDim("light.legacy_nodim"), false, "light with empty modes and no brightness must not be dimmable");
  assert.strictEqual(h1.core.canDim(null), false, "null entity must not be dimmable");
  assert.strictEqual(h1.core.canDim("light.dimmable_white"), true, "brightness mode light must be dimmable");
  assert.strictEqual(h1.core.canDim("light.color_bulb"), true, "color light must be dimmable");
  assert.strictEqual(h1.core.canDim("light.legacy_dim"), true, "legacy light with brightness must be dimmable");
  assert.strictEqual(h1.core.canDim("light.legacy_zero"), true, "legacy light with brightness=0 must be dimmable");

  // animSectionHtml gating
  assert.strictEqual(h1.core.animSectionHtml("switch.kitchen_kettle"), "", "switch.* must render empty animation HTML");
  assert.strictEqual(h1.core.animSectionHtml("light.relay_onoff"), "", "onoff-only light must render empty animation HTML");
  const whiteHtml = h1.core.animSectionHtml("light.dimmable_white");
  assert.ok(whiteHtml.includes('data-anim="candle"'), "dimmable white light must render brightness presets");
  assert.ok(!whiteHtml.includes('data-anim="neon"'), "dimmable white light must omit color-only presets");
  const colorHtml = h1.core.animSectionHtml("light.color_bulb");
  assert.ok(colorHtml.includes('data-anim="neon"'), "color light must render color presets");

  // startAnim rejects switch.* and onoff-only light with error toast when silent is falsy
  h1.core.startAnim("switch.kitchen_kettle", "candle");
  assert.strictEqual(h1.core.anims.size, 0, "switch.* must not start an animation");
  assert.strictEqual(h1.intervals.size, 0, "switch.* must not schedule an interval");
  assert.strictEqual(h1.serviceCalls.length, 0, "switch.* must not call turn_on");
  assert.strictEqual(h1.store.amap_anims, undefined, "switch.* must not persist to localStorage");
  assert.strictEqual(h1.toasts.length, 1);
  assert.strictEqual(h1.toasts[0].bad, true, "non-silent switch rejection must show error toast");

  h1.core.startAnim("light.relay_onoff", "breathe");
  assert.strictEqual(h1.core.anims.size, 0, "onoff-only light must not start an animation");
  assert.strictEqual(h1.toasts.length, 2);
  assert.strictEqual(h1.toasts[1].bad, true, "non-silent onoff rejection must show error toast");

  // silent=true suppresses toast
  h1.core.startAnim("switch.kitchen_kettle", "candle", 0, true);
  assert.strictEqual(h1.toasts.length, 2, "silent rejection must not toast");

  // Dimmable light starts normally
  h1.core.startAnim("light.dimmable_white", "candle");
  await flushMicrotasks();
  assert.strictEqual(h1.core.anims.has("light.dimmable_white"), true);
  assert.strictEqual(h1.intervals.size, 1);
  assert.strictEqual(h1.serviceCalls.length, 1);
  assert.strictEqual(h1.serviceCalls[0].dom, "light");
  assert.strictEqual(h1.serviceCalls[0].svc, "turn_on");
  assert.strictEqual(typeof h1.serviceCalls[0].data.brightness, "number");
  assert.strictEqual(typeof h1.serviceCalls[0].data.transition, "number");

  // 2. restoreAnims prunes stale switch.* and online onoff-only entries while preserving unavailable dimmable lights
  const h2 = makeHarness({
    initialStore: {
      amap_anims: JSON.stringify({
        "switch.kitchen_kettle": { id: "candle", off: 0 },
        "light.relay_onoff": { id: "breathe", off: 0.1 },
        "light.offline_dim": { id: "star", off: 0.25 },
        "light.online_dim": { id: "wake", off: 0.5 },
      }),
    },
    states: {
      "switch.kitchen_kettle": { state: "on", attributes: {} },
      "light.relay_onoff": { state: "on", attributes: { supported_color_modes: ["onoff"] } },
      "light.offline_dim": { state: "unavailable", attributes: { supported_color_modes: ["brightness"] } },
      "light.online_dim": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  h2.core.restoreAnims();
  await flushMicrotasks();
  assert.strictEqual(h2.core.anims.has("light.online_dim"), true, "online dimmable light must resume");
  assert.strictEqual(h2.core.anims.has("switch.kitchen_kettle"), false, "switch.* must not resume");
  assert.strictEqual(h2.core.anims.has("light.relay_onoff"), false, "onoff-only light must not resume");
  assert.strictEqual(h2.core.anims.has("light.offline_dim"), false, "unavailable light must wait");
  const persistedAfterRestore = JSON.parse(h2.store.amap_anims);
  assert.deepStrictEqual(
    Object.keys(persistedAfterRestore).sort(),
    ["light.offline_dim", "light.online_dim"],
    "restoreAnims must prune switch.* and onoff-only entries while keeping unavailable dimmable lights"
  );

  // When ONLY stale switch.* was persisted, restoreAnims removes amap_anims cleanly
  const h2b = makeHarness({
    initialStore: {
      amap_anims: JSON.stringify({ "switch.kitchen_kettle": { id: "candle", off: 0 } }),
    },
    states: {
      "switch.kitchen_kettle": { state: "on", attributes: {} },
    },
  });
  h2b.core.restoreAnims();
  assert.strictEqual(h2b.store.amap_anims, undefined, "stale switch-only storage must be pruned to empty");

  // 3. Offline and hidden pausing with reconnect / visibility recovery (no bad count, no offline toast, no storage wipe)
  const h3 = makeHarness({
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  h3.core.startAnim("light.desk", "candle");
  await flushMicrotasks();
  assert.strictEqual(h3.serviceCalls.length, 1);
  const toastsAfterStart = h3.toasts.length;

  // Go offline for 5 ticks (> 3)
  h3.ha.connected = false;
  for (let i = 0; i < 5; i++) {
    h3.tickAllIntervals();
    await flushMicrotasks();
  }
  assert.strictEqual(h3.serviceCalls.length, 1, "offline ticks must not call _svc");
  assert.strictEqual(h3.toasts.length, toastsAfterStart, "offline ticks must not show offline toasts");
  assert.strictEqual(h3.core.anims.has("light.desk"), true, "offline ticks must keep job in this.anims");
  assert.strictEqual(h3.core.anims.get("light.desk").bad, 0, "offline ticks must not increment bad count");
  assert.ok(h3.store.amap_anims && JSON.parse(h3.store.amap_anims)["light.desk"], "offline ticks must preserve localStorage.amap_anims");

  // Reconnect -> resumes cleanly
  h3.ha.connected = true;
  h3.tickAllIntervals();
  await flushMicrotasks();
  assert.strictEqual(h3.serviceCalls.length, 2, "reconnect must resume sending animation commands");
  assert.strictEqual(h3.core.anims.get("light.desk").bad, 0);

  // Document hidden for 5 ticks -> pauses cleanly without wiping storage
  h3.doc.hidden = true;
  for (let i = 0; i < 5; i++) {
    h3.tickAllIntervals();
    await flushMicrotasks();
  }
  assert.strictEqual(h3.serviceCalls.length, 2, "hidden ticks must not call _svc");
  assert.strictEqual(h3.core.anims.has("light.desk"), true, "hidden ticks must keep job active");
  assert.strictEqual(h3.core.anims.get("light.desk").bad, 0);
  assert.ok(h3.store.amap_anims && JSON.parse(h3.store.amap_anims)["light.desk"]);

  // Visible again -> resumes cleanly
  h3.doc.hidden = false;
  h3.tickAllIntervals();
  await flushMicrotasks();
  assert.strictEqual(h3.serviceCalls.length, 3, "becoming visible must resume sending commands");

  // 4. Mid-request disconnect resets jj.busy without incrementing jj.bad
  const h4 = makeHarness({
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  let rejectInFlight = null;
  h4.setServiceHandler(() => new Promise((resolve, reject) => { rejectInFlight = reject; }));
  h4.core.startAnim("light.desk", "candle");
  assert.strictEqual(h4.core.anims.get("light.desk").busy, true);
  // Connection drops mid-request and callService rejects
  h4.ha.connected = false;
  rejectInFlight(new Error("WebSocket closed"));
  await flushMicrotasks();
  assert.strictEqual(h4.core.anims.has("light.desk"), true, "mid-request disconnect must keep job");
  assert.strictEqual(h4.core.anims.get("light.desk").busy, false, "mid-request disconnect must reset busy");
  assert.strictEqual(h4.core.anims.get("light.desk").bad, 0, "mid-request disconnect must not increment bad");

  // 5. Three consecutive genuine service failures while connected stop the animation and clear storage
  const h5 = makeHarness({
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  h5.setServiceHandler(() => Promise.reject(new Error("HTTP 500")));
  h5.core.startAnim("light.desk", "candle");
  await flushMicrotasks();
  assert.strictEqual(h5.core.anims.has("light.desk"), true);
  assert.strictEqual(h5.core.anims.get("light.desk").bad, 1);

  h5.tickAllIntervals();
  await flushMicrotasks();
  assert.strictEqual(h5.core.anims.has("light.desk"), true);
  assert.strictEqual(h5.core.anims.get("light.desk").bad, 2);

  h5.tickAllIntervals();
  await flushMicrotasks();
  assert.strictEqual(h5.core.anims.has("light.desk"), false, "3rd connected failure must stop animation");
  assert.strictEqual(h5.intervals.size, 0, "3rd connected failure must clear interval");
  assert.strictEqual(h5.store.amap_anims, undefined, "3rd connected failure must remove from localStorage");
  assert.ok(h5.toasts.some((t) => t.bad && t.msg.includes("3 commands failed")));

  // 6. destroy() clears all animation intervals while preserving localStorage.amap_anims, and rebind() resumes
  const h6 = makeHarness({
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
      "light.floor": { state: "on", attributes: { friendly_name: "Floor", supported_color_modes: ["hs"] } },
    },
  });
  h6.core.startAnim("light.desk", "candle");
  h6.core.startAnim("light.floor", "neon");
  await flushMicrotasks();
  assert.strictEqual(h6.core.anims.size, 2);
  assert.strictEqual(h6.intervals.size, 2);
  const persistedBeforeDestroy = h6.store.amap_anims;
  assert.ok(persistedBeforeDestroy);

  const card = new h6.ApartmentMapCard();
  card.core = h6.core;
  card.disconnectedCallback();

  assert.strictEqual(h6.core._destroyed, true);
  assert.strictEqual(h6.core.anims.size, 0, "destroy() must clear this.anims");
  assert.strictEqual(h6.intervals.size, 0, "destroy() must clear all animation intervals");
  assert.strictEqual(h6.core._animsPending, true, "destroy() must mark _animsPending = true");
  assert.strictEqual(h6.store.amap_anims, persistedBeforeDestroy, "destroy() must preserve localStorage.amap_anims");

  // Remount via connectedCallback -> rebind() resumes persisted jobs when statesLoaded === true
  const callsBeforeRemount = h6.serviceCalls.length;
  card.connectedCallback();
  await flushMicrotasks();
  assert.strictEqual(h6.core._destroyed, false);
  assert.strictEqual(h6.core._animsPending, false);
  assert.strictEqual(h6.core.anims.size, 2, "rebind() must resume persisted animations when statesLoaded is true");
  // 2 animation intervals + 2 core timers (clock + idle)
  assert.strictEqual(h6.intervals.size, 4, "rebind() must restore clock, idle, and animation intervals");
  assert.strictEqual(h6.serviceCalls.length, callsBeforeRemount + 2, "resumed animations must step on remount");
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
            f"MapCore animation Node.js test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_step_anim_skips_refresh_and_preserves_rest_bridge_etag(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const animHelpersStart = src.indexOf("function hueLerp(a, b, f) {");
const rbStart = src.indexOf("class RestBridge {");
const hbStart = src.indexOf("class HassBridge {");
assert(
  animHelpersStart > 0 && rbStart > animHelpersStart && hbStart > rbStart,
  "Could not locate MapCore / RestBridge boundaries"
);

const code =
  src.slice(animHelpersStart, hbStart) +
  "\nmodule.exports = { MapCore, RestBridge, ANIMS };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = { hidden: false, addEventListener: () => {}, removeEventListener: () => {} };

let nextTimerId = 1;
const intervals = new Map();
const setIntervalMock = (fn, delay) => {
  const id = nextTimerId++;
  intervals.set(id, { fn, delay });
  return id;
};
const clearIntervalMock = (id) => {
  intervals.delete(id);
};

const fetchCalls = [];
let fetchHandler = null;
const fetch = (url, opts) => {
  fetchCalls.push({ url, opts: opts || {} });
  return Promise.resolve(fetchHandler(url, opts || {}));
};

const sandbox = {
  KNOWN: {},
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: setIntervalMock,
  clearInterval: clearIntervalMock,
  safeImageUrl: () => null,
  module: { exports: null },
};

vm.runInNewContext(code, sandbox);
const { MapCore, RestBridge } = sandbox.module.exports;

const core = Object.create(MapCore.prototype);
core._destroyed = false;
core._animsPending = false;
core.anims = new Map();
core.states = {};
core.statesLoaded = true;
core.L = { rooms: [], lights: [] };
core.setBridge = (b) => { core.ha = b; };
core.setConn = () => {};
core.setStates = (m) => { core.states = m; };
core.paintEntity = () => {};
core.paintTray = () => {};
core.paintChips = () => {};
core.refreshAnimChips = () => {};
core.toast = () => {};

(async () => {
  // 1. Connect RestBridge in proxy mode and cache initial ETag
  fetchHandler = (url, opts) => {
    if (url.endsWith("/api/states?scope=map")) {
      return {
        ok: true,
        status: 200,
        headers: makeHeaders({ ETag: '"etag-anim-1"' }),
        json: async () => [
          {
            entity_id: "light.desk",
            state: "on",
            attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"], brightness: 180 },
          },
        ],
      };
    }
    throw new Error("Unexpected fetch during connect: " + url);
  };

  const bridge = new RestBridge(core);
  await flushMicrotasks();
  assert.strictEqual(bridge.connected, true);
  assert.strictEqual(bridge._etag, '"etag-anim-1"');

  let refreshCallCount = 0;
  const origRefresh = bridge.refresh.bind(bridge);
  bridge.refresh = function(eid) {
    refreshCallCount += 1;
    return origRefresh(eid);
  };

  // 2. Start candle animation and run multiple stepAnim ticks
  fetchCalls.length = 0;
  fetchHandler = (url, opts) => {
    if (url.endsWith("/api/services/light/turn_on")) {
      return { ok: true, status: 200, headers: makeHeaders({}), json: async () => [] };
    }
    if (url.endsWith("/api/states?scope=map")) {
      assert.strictEqual(opts.headers["If-None-Match"], '"etag-anim-1"', "Poll during active animation must send If-None-Match");
      return { ok: false, status: 304, headers: makeHeaders({ ETag: '"etag-anim-1"' }) };
    }
    throw new Error("Unexpected fetch during animation ticks: " + url);
  };

  core.startAnim("light.desk", "candle");
  await flushMicrotasks();
  for (let i = 0; i < 3; i++) {
    for (const entry of Array.from(intervals.values())) {
      entry.fn();
    }
    await flushMicrotasks();
  }

  const servicePosts = fetchCalls.filter((c) => c.url.endsWith("/api/services/light/turn_on"));
  const singleEntityGets = fetchCalls.filter((c) => c.url.includes("/api/states/light.desk"));
  assert.strictEqual(servicePosts.length, 4, "Initial tick + 3 interval ticks must send 4 turn_on commands");
  assert.strictEqual(refreshCallCount, 0, "stepAnim ticks must not call ha.refresh");
  assert.strictEqual(singleEntityGets.length, 0, "stepAnim ticks must not fetch /api/states/<eid>");
  assert.strictEqual(bridge._etag, '"etag-anim-1"', "stepAnim ticks must not clear RestBridge._etag");

  // 3. Poll while animation is active still gets HTTP 304 using preserved _etag
  await bridge.poll();
  assert.strictEqual(bridge._etag, '"etag-anim-1"', "HTTP 304 poll must preserve _etag during animation");

  // 4. Interactive core.call() still preempts animation, calls ha.refresh(eid), and invalidates _etag
  fetchHandler = (url) => {
    if (url.endsWith("/api/services/light/turn_off")) {
      return { ok: true, status: 200, headers: makeHeaders({}), json: async () => [] };
    }
    if (url.endsWith("/api/states/light.desk")) {
      return {
        ok: true,
        status: 200,
        headers: makeHeaders({}),
        json: async () => ({
          entity_id: "light.desk",
          state: "off",
          attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] },
        }),
      };
    }
    throw new Error("Unexpected fetch during interactive call: " + url);
  };

  const ok = await core.call("turn_off", { entity_id: "light.desk" });
  assert.strictEqual(ok, true);
  assert.strictEqual(core.anims.has("light.desk"), false, "Interactive call must stop active animation");
  assert.strictEqual(refreshCallCount, 1, "Interactive call must still invoke ha.refresh");
  assert.strictEqual(bridge._etag, null, "Interactive call refresh must invalidate _etag");
  assert.strictEqual(core.states["light.desk"].state, "off");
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
            f"stepAnim skipRefresh / ETag preservation test failed:\n{proc.stdout}\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
