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

        prune_start = src.index("pruneUnmappedAnims() {")
        prune_end = src.index("persistAnims() {", prune_start)
        prune_block = src[prune_start:prune_end]

        all_off_start = src.index("async allOff(requireConfirm) {")
        all_off_end = src.index("bindHeader() {", all_off_start)
        all_off_block = src[all_off_start:all_off_end]

        start_anim_end = src.index("async stepAnim(e) {", anim_start)
        start_anim_block = src[anim_start:start_anim_end]

        stop_to_restore_start = src.index("stopAnim(e, msg, bad) {", anim_start)
        stop_to_restore_end = src.index("animSectionHtml(e) {", stop_to_restore_start)
        stop_to_restore_block = src[stop_to_restore_start:stop_to_restore_end]

        for label, block in (
            ("lifecycle", lifecycle_block),
            ("capability", cap_block),
            ("animation", anim_block),
            ("pruneUnmappedAnims", prune_block),
            ("allOff", all_off_block),
        ):
            self.assertNotIn("?.", block, f"{label} block must not use optional chaining")
            self.assertNotIn("??", block, f"{label} block must not use nullish coalescing")
            self.assertNotIn(".finally(", block, f"{label} block must not use Promise.prototype.finally")
            self.assertNotIn("AbortController", block, f"{label} block must not use AbortController")

        for label, block in (
            ("startAnim", start_anim_block),
            ("stop/prune/persist/restoreAnims", stop_to_restore_block),
            ("allOff", all_off_block),
        ):
            self.assertNotIn("let ", block, f"{label} block must use ES5 var instead of let")
            self.assertNotIn("const ", block, f"{label} block must use ES5 var instead of const")
            self.assertNotIn("=>", block, f"{label} block must use ES5 function instead of arrow functions")
            self.assertNotIn("`", block, f"{label} block must not use template literals")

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

    def test_offline_start_deferred_recovery_removal_and_all_off(self):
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
assert(
  animHelpersStart > 0 && rbStart > animHelpersStart,
  "Could not locate MapCore boundaries"
);

const code =
  src.slice(animHelpersStart, rbStart) +
  "\nmodule.exports = { MapCore, ANIMS };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeEl(tag) {
  const attrs = {};
  const classes = new Set();
  const children = [];
  const listeners = {};
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    innerHTML: "",
    title: "",
    value: "",
    dataset: {},
    style: {},
    children,
    onclick: null,
    onchange: null,
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      contains: (c) => classes.has(c),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) classes.add(c);
        else classes.delete(c);
      },
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    appendChild: (c) => { children.push(c); return c; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    close: () => { el.closed = true; },
    showModal: () => { el.opened = true; },
  };
  return el;
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({}, opts.initialStore || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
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

  const confirmCalls = [];
  let confirmResult = true;
  const confirmMock = (msg) => {
    confirmCalls.push(msg);
    return confirmResult;
  };

  const createdEls = [];
  const doc = {
    hidden: false,
    createElement: (tag) => {
      const el = makeEl(tag);
      createdEls.push(el);
      return el;
    },
    addEventListener: () => {},
    removeEventListener: () => {},
  };

  const sandbox = {
    KNOWN: {},
    P: { lamp: "#ffb", faint: "#888", ui: "#fff" },
    DEFAULT: {
      meta: { name: "Default", grid: 25 },
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [{ e: "light.default_lamp", x: 50, y: 50 }],
      hidden: [],
    },
    HINT_EDIT: "edit",
    HINT_LIVE: "live",
    validateLayout: (j) => !!(j && Array.isArray(j.rooms) && Array.isArray(j.lights)),
    localStorage,
    document: doc,
    confirm: confirmMock,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: setIntervalMock,
    clearInterval: clearIntervalMock,
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(code, sandbox);
  const { MapCore, ANIMS } = sandbox.module.exports;

  const serviceCalls = [];
  const ha = {
    connected: opts.connected !== undefined ? !!opts.connected : true,
    lastError: opts.lastError || "",
    callService: (dom, svc, data) => {
      serviceCalls.push({ dom, svc, data: JSON.parse(JSON.stringify(data)) });
      return Promise.resolve();
    },
  };

  const domById = {
    "#tray": makeEl("div"),
    "#trayTitle": makeEl("div"),
    "#addRoom": makeEl("button"),
    "#undoTray": makeEl("button"),
    "#exp": makeEl("button"),
    "#imp": makeEl("button"),
    "#reset": makeEl("button"),
    "#bUndo": makeEl("button"),
    "#hint": makeEl("div"),
    "#closeImport": makeEl("button"),
    "#doImport": makeEl("button"),
    "#dlgImport": makeEl("dialog"),
    "#jsonIn": makeEl("textarea"),
    "#fileIn": makeEl("input"),
    "#closeSettings": makeEl("button"),
    "#saveSettings": makeEl("button"),
    "#dlgSettings": makeEl("dialog"),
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
  core._deferredAnims = {};
  core._prevSigs = null;
  core.EDIT = false;
  core.kiosk = false;
  core.undoStack = [];
  core.anims = new Map();
  core.states = Object.assign({}, opts.states || {});
  core.statesLoaded = opts.statesLoaded !== undefined ? !!opts.statesLoaded : true;
  core.L = opts.L !== undefined ? opts.L : {
    rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
    lights: [],
    hidden: [],
  };
  core.ha = opts.ha === null ? null : ha;
  core.gGuides = { innerHTML: "" };
  core.el = (sel) => domById[sel] || null;
  core.paint = () => {};
  core.paintLamps = () => {};
  core.paintRoomsDynamic = () => {};
  core.paintEntity = () => {};
  core.paintTray = () => {};
  core.paintChips = () => {};
  core.syncSheet = () => {};
  core.setDay = () => {};
  core.roomColor = () => "#444";
  core.refreshAnimChips = () => {};
  core.save = () => {};
  core.toast = (msg, bad) => toasts.push({ msg, bad: !!bad });

  return {
    MapCore,
    ANIMS,
    core,
    ha,
    store,
    intervals,
    clearedIntervals,
    serviceCalls,
    toasts,
    domById,
    createdEls,
    confirmCalls,
    setConfirmResult: (v) => { confirmResult = !!v; },
  };
}

(async () => {
  // 1. Offline startAnim() rejection (connected=false with/without lastError, ha=null, silent=true)
  const h1 = makeHarness({
    connected: false,
    lastError: "Bridge disconnected",
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  h1.core.startAnim("light.desk", "candle");
  assert.strictEqual(h1.core.anims.size, 0, "offline startAnim must not add to this.anims");
  assert.strictEqual(h1.intervals.size, 0, "offline startAnim must not schedule interval");
  assert.strictEqual(h1.serviceCalls.length, 0, "offline startAnim must not call service");
  assert.strictEqual(h1.store.amap_anims, undefined, "offline startAnim must not persist to localStorage");
  assert.strictEqual(h1.toasts.length, 1);
  assert.strictEqual(h1.toasts[0].bad, true);
  assert.strictEqual(h1.toasts[0].msg, "Desk: Bridge disconnected");

  h1.ha.lastError = "";
  h1.core.startAnim("light.desk", "candle");
  assert.strictEqual(h1.toasts.length, 2);
  assert.strictEqual(h1.toasts[1].bad, true);
  assert.strictEqual(h1.toasts[1].msg, "Desk: Home Assistant offline");

  // silent=true suppresses toast while still rejecting offline start
  h1.core.startAnim("light.desk", "candle", 0, true);
  assert.strictEqual(h1.toasts.length, 2, "silent offline startAnim must not toast");
  assert.strictEqual(h1.core.anims.size, 0);

  // ha === null also rejects cleanly
  const h1b = makeHarness({
    ha: null,
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  h1b.core.startAnim("light.desk", "candle");
  assert.strictEqual(h1b.core.anims.size, 0);
  assert.strictEqual(h1b.toasts.length, 1);
  assert.strictEqual(h1b.toasts[0].bad, true);
  assert.strictEqual(h1b.toasts[0].msg, "Desk: Home Assistant offline");

  // 2. Deferred lamp recovery across offline restore, sibling persistAnims, setStates poll, stopAnim, and destroy
  const initialPersisted = JSON.stringify({
    "light.online_dim": { id: "candle", off: 0.1 },
    "light.offline_dim": { id: "breathe", off: 0.25 },
    "light.hidden_dim": { id: "star", off: 0.4 },
  });
  const h2 = makeHarness({
    connected: false,
    initialStore: { amap_anims: initialPersisted },
    L: {
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [
        { e: "light.online_dim", x: 50, y: 50 },
        { e: "light.offline_dim", x: 80, y: 50 },
        { e: "light.sibling", x: 110, y: 50 },
      ],
      hidden: ["light.hidden_dim"],
    },
    states: {
      "light.online_dim": { state: "on", attributes: { friendly_name: "Online", supported_color_modes: ["brightness"] } },
      "light.offline_dim": { state: "unavailable", attributes: { friendly_name: "Offline", supported_color_modes: ["brightness"] } },
      "light.hidden_dim": { state: "on", attributes: { friendly_name: "Hidden", supported_color_modes: ["brightness"] } },
      "light.sibling": { state: "on", attributes: { friendly_name: "Sibling", supported_color_modes: ["brightness"] } },
    },
  });

  // While offline, restoreAnims returns early without clearing _animsPending or mutating storage
  h2.core.restoreAnims();
  assert.strictEqual(h2.core._animsPending, true, "offline restoreAnims must keep _animsPending true");
  assert.strictEqual(h2.core.anims.size, 0, "offline restoreAnims must not start timers");
  assert.strictEqual(h2.store.amap_anims, initialPersisted, "offline restoreAnims must preserve storage");

  // Connect and deliver states via setStates()
  h2.ha.connected = true;
  h2.core.setStates(h2.core.states);
  await flushMicrotasks();
  assert.strictEqual(h2.core.anims.has("light.online_dim"), true, "online lamp must restore");
  assert.strictEqual(h2.core.anims.has("light.offline_dim"), false, "unavailable lamp must remain deferred");
  assert.strictEqual(h2.core.anims.has("light.hidden_dim"), false, "hidden lamp must not restore");
  assert.strictEqual(h2.core._animsPending, true, "_animsPending must stay true while deferred lamps exist");
  assert.deepStrictEqual(
    Object.keys(h2.core._deferredAnims),
    ["light.offline_dim"],
    "only valid non-hidden deferred lamps must remain in _deferredAnims"
  );
  assert.deepStrictEqual(
    Object.keys(JSON.parse(h2.store.amap_anims)).sort(),
    ["light.offline_dim", "light.online_dim"],
    "hidden lamp must be pruned while deferred lamp is persisted"
  );

  // Sibling startAnim and stopAnim trigger persistAnims without wiping deferred lamp
  h2.core.startAnim("light.sibling", "wake");
  await flushMicrotasks();
  h2.core.stopAnim("light.online_dim");
  assert.deepStrictEqual(
    Object.keys(JSON.parse(h2.store.amap_anims)).sort(),
    ["light.offline_dim", "light.sibling"],
    "sibling persistAnims calls must preserve deferred lamp in localStorage"
  );
  assert.strictEqual(h2.core._animsPending, true, "_animsPending must remain true until deferred lamp recovers");

  // Later setStates poll reports light.offline_dim back online -> auto-recovers
  const recoveredStates = Object.assign({}, h2.core.states, {
    "light.offline_dim": { state: "on", attributes: { friendly_name: "Offline", supported_color_modes: ["brightness"] } },
  });
  h2.core.setStates(recoveredStates);
  await flushMicrotasks();
  assert.strictEqual(h2.core.anims.has("light.offline_dim"), true, "deferred lamp must recover on subsequent setStates poll");
  assert.strictEqual(h2.core._animsPending, false, "_animsPending must clear once all deferred lamps recover");
  assert.deepStrictEqual(Object.keys(h2.core._deferredAnims), [], "_deferredAnims must be empty after recovery");

  // destroy() clears _deferredAnims without wiping localStorage
  h2.core._deferredAnims = { "light.pending_x": { id: "candle", off: 0.2 } };
  const storeBeforeDestroy = h2.store.amap_anims;
  h2.core.destroy();
  assert.deepStrictEqual(Object.keys(h2.core._deferredAnims), [], "destroy() must clear _deferredAnims");
  assert.strictEqual(h2.store.amap_anims, storeBeforeDestroy, "destroy() must not wipe localStorage");

  // stopAnim() removes a deferred-only lamp from _deferredAnims and localStorage
  const h2b = makeHarness({
    initialStore: { amap_anims: JSON.stringify({ "light.offline_dim": { id: "breathe", off: 0.25 } }) },
    L: {
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [{ e: "light.offline_dim", x: 60, y: 50 }],
      hidden: [],
    },
    states: {
      "light.offline_dim": { state: "unavailable", attributes: { friendly_name: "Offline", supported_color_modes: ["brightness"] } },
    },
  });
  h2b.core.restoreAnims();
  assert.strictEqual(h2b.core._animsPending, true);
  assert.ok(h2b.core._deferredAnims["light.offline_dim"]);
  h2b.core.stopAnim("light.offline_dim");
  assert.strictEqual(h2b.core._deferredAnims["light.offline_dim"], undefined);
  assert.strictEqual(h2b.core._animsPending, false);
  assert.strictEqual(h2b.store.amap_anims, undefined);

  // 3. Lamp removal (rm.onclick) and layout replacements (pruneUnmappedAnims, undo, #doImport, #reset)
  const h3 = makeHarness({
    L: {
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [
        { e: "light.a", x: 50, y: 50 },
        { e: "light.b", x: 100, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.a": { state: "on", attributes: { friendly_name: "Lamp A", supported_color_modes: ["brightness"] } },
      "light.b": { state: "on", attributes: { friendly_name: "Lamp B", supported_color_modes: ["brightness"] } },
      "light.c": { state: "on", attributes: { friendly_name: "Lamp C", supported_color_modes: ["brightness"] } },
    },
  });
  h3.core.startAnim("light.a", "candle");
  h3.core.startAnim("light.b", "breathe");
  await flushMicrotasks();
  assert.strictEqual(h3.core.anims.size, 2);

  // rm.onclick in buildTrayEdit stops animation on removed lamp
  h3.core.buildTrayEdit();
  const rmBtnA = h3.createdEls.find((el) => el.getAttribute("data-rm") === "light.a");
  assert.ok(rmBtnA && typeof rmBtnA.onclick === "function", "rm button for light.a must be wired");
  rmBtnA.onclick();
  assert.strictEqual(h3.core.anims.has("light.a"), false, "rm.onclick must stop animation on removed lamp");
  assert.strictEqual(h3.core.anims.has("light.b"), true, "rm.onclick must keep animation on remaining lamp");
  assert.strictEqual(h3.core.L.hidden.indexOf("light.a") !== -1, true, "rm.onclick must record hidden lamp");
  assert.deepStrictEqual(Object.keys(JSON.parse(h3.store.amap_anims)), ["light.b"]);

  // undo() prunes animations for lamps not present in restored layout
  h3.core.EDIT = true;
  h3.core.pushUndo(); // snapshot with [light.b]
  h3.core.L.lights.push({ e: "light.c", x: 120, y: 50 });
  h3.core.startAnim("light.c", "star");
  await flushMicrotasks();
  assert.strictEqual(h3.core.anims.has("light.c"), true);
  h3.core.undo();
  assert.strictEqual(h3.core.anims.has("light.c"), false, "undo() must stop animation for lamp removed by undo");
  assert.strictEqual(h3.core.anims.has("light.b"), true, "undo() must keep animation for still-mapped lamp");

  // #doImport prunes animations for lamps missing from imported layout (and not merged from states)
  h3.core.bindDialogs();
  h3.core.states = {
    "light.default_lamp": { state: "on", attributes: { friendly_name: "Default", supported_color_modes: ["brightness"] } },
  };
  h3.domById["#jsonIn"].value = JSON.stringify({
    rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
    lights: [{ e: "light.default_lamp", x: 50, y: 50 }],
    hidden: [],
  });
  h3.domById["#doImport"].onclick();
  assert.strictEqual(h3.core.anims.has("light.b"), false, "#doImport must stop animation for unmapped lamp");
  assert.strictEqual(h3.store.amap_anims, undefined, "#doImport must clean localStorage when no anims remain");

  // #reset prunes animations for lamps missing from default layout
  h3.core.states = {
    "light.default_lamp": { state: "on", attributes: { friendly_name: "Default", supported_color_modes: ["brightness"] } },
    "light.custom": { state: "on", attributes: { friendly_name: "Custom", supported_color_modes: ["brightness"] } },
  };
  h3.core.L.lights.push({ e: "light.custom", x: 90, y: 90 });
  h3.core.startAnim("light.custom", "candle");
  h3.core._deferredAnims["light.ghost"] = { id: "wake", off: 0.3 };
  await flushMicrotasks();
  // Remove light.custom from states so mergeEntities doesn't re-add it on reset
  delete h3.core.states["light.custom"];
  h3.setConfirmResult(true);
  h3.core.buildTrayEdit();
  h3.domById["#reset"].onclick();
  assert.strictEqual(h3.core.anims.has("light.custom"), false, "#reset must stop active animation on unmapped lamp");
  assert.strictEqual(h3.core._deferredAnims["light.ghost"], undefined, "#reset must prune deferred unmapped lamp");
  assert.strictEqual(h3.store.amap_anims, undefined);

  // pruneUnmappedAnims safely no-ops when core.L is missing
  const hNoL = makeHarness({
    L: null,
    states: {
      "light.desk": { state: "on", attributes: { friendly_name: "Desk", supported_color_modes: ["brightness"] } },
    },
  });
  hNoL.core.startAnim("light.desk", "candle");
  await flushMicrotasks();
  hNoL.core.pruneUnmappedAnims();
  assert.strictEqual(hNoL.core.anims.has("light.desk"), true, "pruneUnmappedAnims must guard missing core.L");

  // 4. allOff() stops active and deferred animations on mapped lamps even when reporting "off"
  const h4 = makeHarness({
    L: {
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [
        { e: "light.off_anim", x: 50, y: 50 },
        { e: "light.def_anim", x: 90, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.off_anim": { state: "off", attributes: { friendly_name: "Off Anim", supported_color_modes: ["brightness"] } },
      "light.def_anim": { state: "unavailable", attributes: { friendly_name: "Def Anim", supported_color_modes: ["brightness"] } },
    },
  });
  h4.core.startAnim("light.off_anim", "candle");
  await flushMicrotasks();
  h4.core._deferredAnims["light.def_anim"] = { id: "breathe", off: 0.2 };
  h4.core.persistAnims();
  h4.serviceCalls.length = 0;

  // Canceling confirm() leaves animations running
  h4.setConfirmResult(false);
  await h4.core.allOff(true);
  assert.strictEqual(h4.confirmCalls.length, 1, "allOff(true) must prompt confirm when animated lamps exist");
  assert.strictEqual(h4.core.anims.has("light.off_anim"), true, "canceling allOff must keep active animation running");
  assert.ok(h4.core._deferredAnims["light.def_anim"], "canceling allOff must keep deferred animation");
  assert.strictEqual(h4.serviceCalls.length, 0);

  // Accepting confirm() stops both active and deferred animations on off/unavailable lamps
  h4.setConfirmResult(true);
  await h4.core.allOff(true);
  assert.strictEqual(h4.confirmCalls.length, 2);
  assert.strictEqual(h4.core.anims.has("light.off_anim"), false, "allOff must stop active animation on off lamp");
  assert.strictEqual(h4.core._deferredAnims["light.def_anim"], undefined, "allOff must clear deferred animation");
  assert.strictEqual(h4.intervals.size, 0, "allOff must clear animation timers");
  assert.strictEqual(h4.store.amap_anims, undefined, "allOff must remove stopped animations from localStorage");

  // Calling allOff(true) again when nothing is on or animated returns early without confirm()
  await h4.core.allOff(true);
  assert.strictEqual(h4.confirmCalls.length, 2, "allOff must skip confirm when no lamps are on or animated");

  // Mixed on lamp + off animated lamp: allOff(false) turns off on lamp and stops off animated lamp
  const h5 = makeHarness({
    L: {
      rooms: [{ id: "living", name: "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] }],
      lights: [
        { e: "light.on_lamp", x: 50, y: 50 },
        { e: "light.off_anim", x: 90, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.on_lamp": { state: "on", attributes: { friendly_name: "On Lamp", supported_color_modes: ["brightness"] } },
      "light.off_anim": { state: "off", attributes: { friendly_name: "Off Anim", supported_color_modes: ["brightness"] } },
    },
  });
  h5.core.startAnim("light.off_anim", "candle");
  await flushMicrotasks();
  h5.serviceCalls.length = 0;

  await h5.core.allOff(false);
  assert.strictEqual(h5.serviceCalls.length, 1);
  assert.strictEqual(h5.serviceCalls[0].svc, "turn_off");
  assert.strictEqual(h5.serviceCalls[0].data.entity_id, "light.on_lamp");
  assert.strictEqual(h5.core.anims.has("light.off_anim"), false, "mixed allOff must stop off animated lamp too");
  assert.strictEqual(h5.store.amap_anims, undefined);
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
            f"Offline/deferred/removal/allOff lifecycle test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_unmapped_animation_filtering_on_restore_pull_layout_and_set_config(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const animHelpersStart = src.indexOf("function hueLerp(a, b, f) {");
const tagStart = src.indexOf('const TAG = "apartment-map-card";');
assert(
  animHelpersStart > 0 && tagStart > animHelpersStart,
  "Could not locate MapCore / RestBridge / ApartmentMapCard boundaries"
);

const code =
  src.slice(animHelpersStart, tagStart) +
  "\nmodule.exports = { MapCore, RestBridge, HassBridge, ApartmentMapCard, ANIMS };";

function flushMicrotasks() {
  return new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));
}

function makeRoom(id, name) {
  return { id: id || "living", name: name || "Living", p: [[0, 0], [200, 0], [200, 200], [0, 200]] };
}

function packRemote(RestBridge, layout, atIso) {
  const body = JSON.stringify({
    __kind: RestBridge.STORE_MARK,
    at: atIso,
    layout,
  });
  return { views: [{ title: "internal", cards: [{ type: "markdown", content: body }] }] };
}

function makeHarness(opts) {
  opts = opts || {};
  const store = Object.assign({}, opts.initialStore || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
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

  class HTMLElement {
    constructor() {
      this.style = {};
    }
  }

  const defaultLayout = opts.DEFAULT || {
    meta: { name: "Default", grid: 25, planRev: 5 },
    rooms: [makeRoom("default_room", "Default")],
    lights: [{ e: "light.default_lamp", x: 50, y: 50 }],
    hidden: ["light.hidden_in_default"],
  };

  const sandbox = {
    HTMLElement,
    history: { state: null },
    location: { origin: "http://ha.local" },
    KNOWN: {},
    P: { lamp: "#ffb", faint: "#888", ui: "#fff" },
    DEFAULT: defaultLayout,
    validateLayout: (j) => !!(j && Array.isArray(j.rooms) && Array.isArray(j.lights)),
    localStorage,
    document: { hidden: false, addEventListener: () => {}, removeEventListener: () => {} },
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: setIntervalMock,
    clearInterval: clearIntervalMock,
    safeImageUrl: () => null,
    module: { exports: null },
  };

  vm.runInNewContext(code, sandbox);
  const { MapCore, RestBridge, ApartmentMapCard } = sandbox.module.exports;

  const serviceCalls = [];
  const ha = {
    connected: opts.connected !== undefined ? !!opts.connected : true,
    lastError: "",
    callService: (dom, svc, data) => {
      serviceCalls.push({ dom, svc, data: JSON.parse(JSON.stringify(data)) });
      return Promise.resolve();
    },
  };

  const toasts = [];
  let paints = 0;
  const core = Object.create(MapCore.prototype);
  core._destroyed = false;
  core._animsPending = true;
  core._deferredAnims = {};
  core._prevSigs = null;
  core.EDIT = false;
  core.kiosk = false;
  core.undoStack = [];
  core.anims = new Map();
  core.states = Object.assign({}, opts.states || {});
  core.statesLoaded = opts.statesLoaded !== undefined ? !!opts.statesLoaded : true;
  core.L = opts.L !== undefined ? opts.L : {
    meta: { name: "Initial", grid: 25, planRev: 5 },
    rooms: [makeRoom("living", "Living")],
    lights: [],
    hidden: [],
  };
  core.ha = ha;
  core.el = () => null;
  core.paint = () => { paints++; };
  core.paintLamps = () => {};
  core.paintRoomsDynamic = () => {};
  core.paintEntity = () => {};
  core.paintTray = () => {};
  core.paintChips = () => {};
  core.syncSheet = () => {};
  core.setDay = () => {};
  core.refreshAnimChips = () => {};
  core.save = () => {};
  core.toast = (msg, bad) => toasts.push({ msg, bad: !!bad });

  return {
    MapCore,
    RestBridge,
    ApartmentMapCard,
    core,
    ha,
    store,
    intervals,
    clearedIntervals,
    serviceCalls,
    toasts,
    getPaints: () => paints,
  };
}

function makeBridge(RestBridge, core, remoteCfg) {
  const bridge = Object.create(RestBridge.prototype);
  bridge.core = core;
  bridge.base = "http://ha.local";
  bridge.token = "tok_test";
  bridge.connected = true;
  bridge._destroyed = false;
  bridge._layoutPulled = false;
  bridge._pullingLayout = false;
  bridge._layoutGen = 1;
  bridge.isProxyBase = () => false;
  bridge.callWS = () => Promise.resolve(remoteCfg);
  bridge.saveLayout = () => Promise.resolve({ target: "ha" });
  return bridge;
}

(async () => {
  // 1. restoreAnims() filters out unmapped active and offline entries while preserving mapped ones
  const h1 = makeHarness({
    initialStore: {
      amap_anims: JSON.stringify({
        "light.mapped_on": { id: "candle", off: 0.1 },
        "light.mapped_off": { id: "breathe", off: 0.2 },
        "light.unmapped_on": { id: "star", off: 0.3 },
        "light.unmapped_off": { id: "wake", off: 0.4 },
        "light.hidden_on": { id: "candle", off: 0.5 },
      }),
    },
    L: {
      rooms: [makeRoom("living", "Living")],
      lights: [
        { e: "light.mapped_on", x: 50, y: 50 },
        { e: "light.mapped_off", x: 80, y: 50 },
      ],
      hidden: ["light.hidden_on"],
    },
    states: {
      "light.mapped_on": { state: "on", attributes: { friendly_name: "Mapped On", supported_color_modes: ["brightness"] } },
      "light.mapped_off": { state: "unavailable", attributes: { friendly_name: "Mapped Off", supported_color_modes: ["brightness"] } },
      "light.unmapped_on": { state: "on", attributes: { friendly_name: "Unmapped On", supported_color_modes: ["brightness"] } },
      "light.unmapped_off": { state: "unavailable", attributes: { friendly_name: "Unmapped Off", supported_color_modes: ["brightness"] } },
      "light.hidden_on": { state: "on", attributes: { friendly_name: "Hidden On", supported_color_modes: ["brightness"] } },
    },
  });
  h1.core.restoreAnims();
  await flushMicrotasks();
  assert.strictEqual(h1.core.anims.has("light.mapped_on"), true, "mapped online lamp must resume");
  assert.strictEqual(h1.core.anims.has("light.unmapped_on"), false, "unmapped online lamp must not resume");
  assert.strictEqual(h1.core.anims.has("light.unmapped_off"), false, "unmapped offline lamp must not resume");
  assert.strictEqual(h1.core.anims.has("light.hidden_on"), false, "hidden lamp must not resume");
  assert.deepStrictEqual(
    Object.keys(h1.core._deferredAnims),
    ["light.mapped_off"],
    "only mapped unavailable lamps may stay in _deferredAnims"
  );
  assert.deepStrictEqual(
    Object.keys(JSON.parse(h1.store.amap_anims)).sort(),
    ["light.mapped_off", "light.mapped_on"],
    "unmapped active/offline and hidden lamps must be pruned from localStorage"
  );
  assert.strictEqual(
    h1.serviceCalls.some((c) => c.data.entity_id === "light.unmapped_on"),
    false,
    "unmapped lamp must not receive turn_on service calls"
  );

  // 1b. restoreAnims() skips layout filter when core.L is null or core.L.lights is not an array
  const h1NoL = makeHarness({
    initialStore: {
      amap_anims: JSON.stringify({
        "light.any_on": { id: "candle", off: 0.1 },
        "light.any_off": { id: "breathe", off: 0.2 },
      }),
    },
    L: null,
    states: {
      "light.any_on": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.any_off": { state: "unavailable", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  h1NoL.core.restoreAnims();
  await flushMicrotasks();
  assert.strictEqual(h1NoL.core.anims.has("light.any_on"), true, "missing L must skip layout filter");
  assert.deepStrictEqual(Object.keys(h1NoL.core._deferredAnims), ["light.any_off"]);

  const h1BadLights = makeHarness({
    initialStore: {
      amap_anims: JSON.stringify({ "light.any_on": { id: "candle", off: 0.1 } }),
    },
    L: { rooms: [makeRoom("living", "Living")], lights: null, hidden: [] },
    states: {
      "light.any_on": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  h1BadLights.core.restoreAnims();
  await flushMicrotasks();
  assert.strictEqual(h1BadLights.core.anims.has("light.any_on"), true, "non-array L.lights must skip layout filter");

  // 2a. RestBridge.pullLayout() Branch 1: newer local layout replaces core.L and prunes unmapped/hidden anims after mergeEntities()
  const storeAtOld = Date.parse("2026-01-01T00:00:00Z");
  const localNewerLayout = {
    meta: { name: "LocalNewer", grid: 25, planRev: 5 },
    rooms: [makeRoom("local_room", "Local")],
    lights: [{ e: "light.keep", x: 50, y: 50 }],
    hidden: ["light.removed_active", "light.removed_deferred"],
  };
  const hPullLocal = makeHarness({
    initialStore: {
      amap_layout: JSON.stringify(localNewerLayout),
      amap_layout_at: String(storeAtOld + 60000),
    },
    L: {
      meta: { name: "Init", grid: 25, planRev: 5 },
      rooms: [makeRoom("living", "Living")],
      lights: [
        { e: "light.keep", x: 50, y: 50 },
        { e: "light.automerge", x: 70, y: 50 },
        { e: "light.removed_active", x: 90, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.keep": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.automerge": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.removed_active": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.removed_deferred": { state: "unavailable", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  hPullLocal.core.startAnim("light.keep", "candle");
  hPullLocal.core.startAnim("light.automerge", "breathe");
  hPullLocal.core.startAnim("light.removed_active", "star");
  hPullLocal.core._deferredAnims["light.removed_deferred"] = { id: "wake", off: 0.2 };
  hPullLocal.core.persistAnims();
  await flushMicrotasks();

  const bLocal = makeBridge(
    hPullLocal.RestBridge,
    hPullLocal.core,
    packRemote(hPullLocal.RestBridge, { meta: { planRev: 5 }, rooms: [makeRoom("remote", "Remote")], lights: [], hidden: [] }, "2026-01-01T00:00:00Z")
  );
  await bLocal.pullLayout();
  assert.strictEqual(hPullLocal.core.L.rooms[0].id, "local_room", "Branch 1 must adopt newer local layout");
  assert.strictEqual(hPullLocal.core.anims.has("light.keep"), true, "Branch 1 must preserve mapped lamp animation");
  assert.strictEqual(hPullLocal.core.anims.has("light.automerge"), true, "Branch 1 must preserve live lamp auto-merged by mergeEntities()");
  assert.strictEqual(hPullLocal.core.anims.has("light.removed_active"), false, "Branch 1 must stop active animation on hidden/unmapped lamp");
  assert.strictEqual(hPullLocal.core._deferredAnims["light.removed_deferred"], undefined, "Branch 1 must prune deferred animation on hidden/unmapped lamp");
  assert.deepStrictEqual(
    Object.keys(JSON.parse(hPullLocal.store.amap_anims)).sort(),
    ["light.automerge", "light.keep"],
    "Branch 1 must persist pruned animations"
  );

  // 2b. RestBridge.pullLayout() Branch 2: DEFAULT planRev upgrade replaces core.L and prunes unmapped/hidden anims after mergeEntities()
  const hPullUpgrade = makeHarness({
    L: {
      meta: { name: "Old", grid: 25, planRev: 1 },
      rooms: [makeRoom("old", "Old")],
      lights: [
        { e: "light.default_lamp", x: 50, y: 50 },
        { e: "light.automerge", x: 70, y: 50 },
        { e: "light.hidden_in_default", x: 90, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.default_lamp": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.automerge": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.hidden_in_default": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  hPullUpgrade.core.startAnim("light.default_lamp", "candle");
  hPullUpgrade.core.startAnim("light.automerge", "breathe");
  hPullUpgrade.core.startAnim("light.hidden_in_default", "star");
  hPullUpgrade.core._deferredAnims["light.ghost_def"] = { id: "wake", off: 0.3 };
  hPullUpgrade.core.persistAnims();
  await flushMicrotasks();

  const bUpgrade = makeBridge(
    hPullUpgrade.RestBridge,
    hPullUpgrade.core,
    packRemote(hPullUpgrade.RestBridge, { meta: { planRev: 1 }, rooms: [makeRoom("old", "Old")], lights: [], hidden: [] }, "2026-01-01T00:00:00Z")
  );
  await bUpgrade.pullLayout();
  assert.strictEqual(hPullUpgrade.core.L.rooms[0].id, "default_room", "Branch 2 must upgrade to DEFAULT layout");
  assert.strictEqual(hPullUpgrade.core.anims.has("light.default_lamp"), true, "Branch 2 must keep DEFAULT lamp animation");
  assert.strictEqual(hPullUpgrade.core.anims.has("light.automerge"), true, "Branch 2 must keep live lamp auto-merged by mergeEntities()");
  assert.strictEqual(hPullUpgrade.core.anims.has("light.hidden_in_default"), false, "Branch 2 must stop active animation on lamp hidden in DEFAULT");
  assert.strictEqual(hPullUpgrade.core._deferredAnims["light.ghost_def"], undefined, "Branch 2 must prune deferred animation absent from DEFAULT");
  assert.deepStrictEqual(
    Object.keys(JSON.parse(hPullUpgrade.store.amap_anims)).sort(),
    ["light.automerge", "light.default_lamp"]
  );

  // 2c. RestBridge.pullLayout() Branch 3: remote HA layout replaces core.L and prunes unmapped/hidden anims after mergeEntities()
  const remoteLayout = {
    meta: { name: "Remote", grid: 25, planRev: 5 },
    rooms: [makeRoom("remote_room", "Remote")],
    lights: [{ e: "light.keep", x: 50, y: 50 }],
    hidden: ["light.hidden_remote"],
  };
  const hPullRemote = makeHarness({
    L: {
      meta: { name: "Init", grid: 25, planRev: 5 },
      rooms: [makeRoom("living", "Living")],
      lights: [
        { e: "light.keep", x: 50, y: 50 },
        { e: "light.automerge", x: 70, y: 50 },
        { e: "light.hidden_remote", x: 90, y: 50 },
        { e: "light.gone_active", x: 110, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.keep": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.automerge": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.hidden_remote": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.gone_active": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  hPullRemote.core.startAnim("light.keep", "candle");
  hPullRemote.core.startAnim("light.automerge", "breathe");
  hPullRemote.core.startAnim("light.hidden_remote", "star");
  hPullRemote.core.startAnim("light.gone_active", "wake");
  hPullRemote.core._deferredAnims["light.gone_deferred"] = { id: "candle", off: 0.4 };
  hPullRemote.core.persistAnims();
  await flushMicrotasks();
  // Remove light.gone_active from states so mergeEntities() does not re-add it
  delete hPullRemote.core.states["light.gone_active"];

  const bRemote = makeBridge(
    hPullRemote.RestBridge,
    hPullRemote.core,
    packRemote(hPullRemote.RestBridge, remoteLayout, "2026-01-02T00:00:00Z")
  );
  await bRemote.pullLayout();
  assert.strictEqual(hPullRemote.core.L.rooms[0].id, "remote_room", "Branch 3 must apply remote layout");
  assert.strictEqual(hPullRemote.core.anims.has("light.keep"), true, "Branch 3 must keep mapped lamp animation");
  assert.strictEqual(hPullRemote.core.anims.has("light.automerge"), true, "Branch 3 must keep live lamp auto-merged by mergeEntities()");
  assert.strictEqual(hPullRemote.core.anims.has("light.hidden_remote"), false, "Branch 3 must stop animation on lamp hidden in remote layout");
  assert.strictEqual(hPullRemote.core.anims.has("light.gone_active"), false, "Branch 3 must stop animation on lamp absent from remote layout and states");
  assert.strictEqual(hPullRemote.core._deferredAnims["light.gone_deferred"], undefined, "Branch 3 must prune deferred animation absent from remote layout");
  assert.deepStrictEqual(
    Object.keys(JSON.parse(hPullRemote.store.amap_anims)).sort(),
    ["light.automerge", "light.keep"]
  );

  // 3. ApartmentMapCard.setConfig() replaces core.L and prunes unmapped/hidden active and deferred anims after mergeEntities()
  const hCard = makeHarness({
    L: {
      rooms: [makeRoom("living", "Living")],
      lights: [
        { e: "light.keep", x: 50, y: 50 },
        { e: "light.automerge", x: 70, y: 50 },
        { e: "light.hidden_cfg", x: 90, y: 50 },
        { e: "light.gone_cfg", x: 110, y: 50 },
      ],
      hidden: [],
    },
    states: {
      "light.keep": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.automerge": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.hidden_cfg": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
      "light.gone_cfg": { state: "on", attributes: { supported_color_modes: ["brightness"] } },
    },
  });
  hCard.core.startAnim("light.keep", "candle");
  hCard.core.startAnim("light.automerge", "breathe");
  hCard.core.startAnim("light.hidden_cfg", "star");
  hCard.core.startAnim("light.gone_cfg", "wake");
  hCard.core._deferredAnims["light.gone_cfg_def"] = { id: "candle", off: 0.25 };
  hCard.core.persistAnims();
  await flushMicrotasks();
  delete hCard.core.states["light.gone_cfg"];

  const card = new hCard.ApartmentMapCard();
  card.core = hCard.core;
  card._layoutWritten = false;
  card.setConfig({
    layout: {
      rooms: [makeRoom("cfg_room", "Config")],
      lights: [{ e: "light.keep", x: 40, y: 40 }],
      hidden: ["light.hidden_cfg"],
    },
  });
  assert.strictEqual(hCard.core.L.rooms[0].id, "cfg_room", "setConfig must replace core.L");
  assert.strictEqual(hCard.core.anims.has("light.keep"), true, "setConfig must preserve mapped lamp animation");
  assert.strictEqual(hCard.core.anims.has("light.automerge"), true, "setConfig must preserve live lamp auto-merged by mergeEntities()");
  assert.strictEqual(hCard.core.anims.has("light.hidden_cfg"), false, "setConfig must stop active animation on hidden lamp");
  assert.strictEqual(hCard.core.anims.has("light.gone_cfg"), false, "setConfig must stop active animation on removed lamp");
  assert.strictEqual(hCard.core._deferredAnims["light.gone_cfg_def"], undefined, "setConfig must prune deferred animation on removed lamp");
  assert.deepStrictEqual(
    Object.keys(JSON.parse(hCard.store.amap_anims)).sort(),
    ["light.automerge", "light.keep"]
  );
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
            f"Unmapped restore/pullLayout/setConfig test failed:\n{proc.stdout}\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
