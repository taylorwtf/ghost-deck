#!/usr/bin/env node
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const REPO_ROOT = path.resolve(__dirname, "..");
const AMAP_PATH = path.join(REPO_ROOT, "deck", "amap_es56.js");
const AMAP_SRC = fs.readFileSync(AMAP_PATH, "utf8");

function makeStorage(initial) {
  const store = Object.assign({}, initial || {});
  return {
    getItem(k) {
      return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
    },
    setItem(k, v) {
      store[k] = String(v);
    },
    removeItem(k) {
      delete store[k];
    },
    _dump() {
      return Object.assign({}, store);
    }
  };
}

function loadAmapEnv(opts) {
  opts = opts || {};
  const origin = opts.origin || "http://192.168.0.111:8400";
  const storage = makeStorage(opts.storage);
  const docListeners = {};
  const fetchCalls = [];
  const wsInstances = [];
  const timers = [];
  let nextTimerId = 1;

  const documentMock = {
    activeElement: null,
    getElementById() {
      // Prevent standalone() auto-boot; tests construct MapCore/RestBridge directly.
      return null;
    },
    addEventListener(type, fn) {
      (docListeners[type] = docListeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = docListeners[type];
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatch(type, ev) {
      const arr = (docListeners[type] || []).slice();
      for (const fn of arr) fn(ev);
    }
  };

  class MockWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.sent = [];
      this.closed = false;
      wsInstances.push(this);
    }
    send(data) {
      this.sent.push(JSON.parse(data));
    }
    close() {
      this.closed = true;
      this.readyState = 3;
    }
  }

  const fetchMock = async (url, init) => {
    fetchCalls.push({ url, init: init || {} });
    if (opts.onFetch) return opts.onFetch(url, init || {});
    return {
      ok: true,
      status: 200,
      async json() {
        return [];
      },
      async text() {
        return "";
      }
    };
  };

  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Object,
    Array,
    String,
    Number,
    Boolean,
    Promise,
    Error,
    Map,
    Set,
    RegExp,
    parseInt,
    parseFloat,
    encodeURIComponent,
    decodeURIComponent,
    URLSearchParams,
    HTMLElement: class HTMLElement {},
    customElements: {
      _map: {},
      get(tag) {
        return this._map[tag];
      },
      define(tag, cls) {
        this._map[tag] = cls;
      }
    },
    location: {
      origin,
      search: ""
    },
    localStorage: storage,
    document: documentMock,
    fetch: fetchMock,
    WebSocket: MockWebSocket,
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      const entry = { id, fn, ms, cleared: false };
      timers.push(entry);
      return id;
    },
    clearTimeout(id) {
      const entry = timers.find((t) => t.id === id);
      if (entry) entry.cleared = true;
    },
    setInterval() {
      return nextTimerId++;
    },
    clearInterval() {}
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  const instrumented = AMAP_SRC + "\n;globalThis.__amapExports = { MapCore, RestBridge, HassBridge, DEFAULT };";
  vm.runInNewContext(instrumented, sandbox, { filename: "deck/amap_es56.js" });

  return {
    exports: sandbox.__amapExports,
    document: documentMock,
    localStorage: storage,
    fetchCalls,
    wsInstances,
    timers,
    origin
  };
}

function makeFakeCoreForKeydown(MapCore) {
  const buttons = {};
  const getBtn = (sel) => {
    if (!buttons[sel]) buttons[sel] = {};
    return buttons[sel];
  };
  const toasts = [];
  const core = {
    root: { isConnected: true },
    wrap: {
      // Simulate every map input sitting inside this.wrap
      contains() {
        return true;
      }
    },
    EDIT: true,
    selected: "living",
    undoCalls: 0,
    saveCalls: 0,
    paintCalls: 0,
    editStates: [],
    closeSheetCalls: 0,
    L: {
      rooms: [
        { id: "living", name: "Living Room" },
        { id: "bed", name: "Bedroom" }
      ],
      lights: []
    },
    el: getBtn,
    pushUndo() {
      this.undoCalls += 1;
    },
    undo() {
      this.undoCalls += 1;
    },
    setEdit(v) {
      this.EDIT = v;
      this.editStates.push(v);
    },
    closeSheet() {
      this.closeSheetCalls += 1;
    },
    save() {
      this.saveCalls += 1;
    },
    paint() {
      this.paintCalls += 1;
    },
    toast(msg, warn) {
      toasts.push({ msg, warn: !!warn });
    },
    toasts
  };
  MapCore.prototype.bindHeader.call(core);
  return core;
}

function makeKeyEvent(key, extra) {
  return Object.assign(
    {
      key,
      ctrlKey: false,
      metaKey: false,
      target: null,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      }
    },
    extra || {}
  );
}

async function runTests() {
  let passed = 0;
  async function test(name, fn) {
    await fn();
    passed += 1;
    console.log("PASS:", name);
  }

  await test("keydown guard blocks Backspace, Delete, Ctrl+Z, and Escape inside INPUT/TEXTAREA/SELECT/contentEditable inside this.wrap", () => {
    const env = loadAmapEnv();
    const core = makeFakeCoreForKeydown(env.exports.MapCore);

    const editableCases = [
      { label: "room rename INPUT (activeElement)", active: { tagName: "INPUT" }, target: { tagName: "DIV" } },
      { label: "import TEXTAREA (activeElement)", active: { tagName: "TEXTAREA" }, target: { tagName: "DIV" } },
      { label: "settings SELECT (activeElement)", active: { tagName: "SELECT" }, target: { tagName: "DIV" } },
      { label: "contentEditable (activeElement)", active: { tagName: "DIV", isContentEditable: true }, target: { tagName: "DIV" } },
      { label: "INPUT via ev.target when activeElement is null", active: null, target: { tagName: "input" } },
      { label: "contentEditable via ev.target when activeElement lacks tagName", active: {}, target: { tagName: "SPAN", isContentEditable: true } }
    ];

    for (const c of editableCases) {
      env.document.activeElement = c.active;

      env.document.dispatch("keydown", makeKeyEvent("Backspace", { target: c.target }));
      env.document.dispatch("keydown", makeKeyEvent("Delete", { target: c.target }));
      const undoEv = makeKeyEvent("z", { ctrlKey: true, target: c.target });
      env.document.dispatch("keydown", undoEv);
      env.document.dispatch("keydown", makeKeyEvent("Escape", { target: c.target }));

      assert.strictEqual(core.L.rooms.length, 2, c.label + ": rooms must not be deleted");
      assert.strictEqual(core.selected, "living", c.label + ": selection must remain intact");
      assert.strictEqual(core.undoCalls, 0, c.label + ": undo must not run");
      assert.strictEqual(undoEv.defaultPrevented, false, c.label + ": Ctrl+Z must not be prevented");
      assert.strictEqual(core.EDIT, true, c.label + ": Escape must not exit Edit mode");
    }
  });

  await test("keydown guard handles null/tagless activeElement and still allows canvas shortcuts", () => {
    const env = loadAmapEnv();
    const core = makeFakeCoreForKeydown(env.exports.MapCore);

    // Focus transition where activeElement is null and target is body/svg
    env.document.activeElement = null;
    const undoEv = makeKeyEvent("z", { ctrlKey: true, target: { tagName: "BODY" } });
    env.document.dispatch("keydown", undoEv);
    assert.strictEqual(core.undoCalls, 1, "Ctrl+Z should undo on canvas");
    assert.strictEqual(undoEv.defaultPrevented, true, "Ctrl+Z should call preventDefault on canvas");

    // activeElement lacks tagName; Backspace on canvas should delete selected room
    env.document.activeElement = {};
    env.document.dispatch("keydown", makeKeyEvent("Backspace", { target: { tagName: "SVG" } }));
    assert.strictEqual(core.L.rooms.length, 1, "Backspace on canvas should delete selected room");
    assert.strictEqual(core.selected, null, "selected room should be cleared");
    assert.strictEqual(core.saveCalls, 1, "save() should be called after deleting room");

    // Escape on canvas should exit Edit mode
    env.document.dispatch("keydown", makeKeyEvent("Escape", { target: { tagName: "BODY" } }));
    assert.strictEqual(core.EDIT, false, "Escape on canvas should exit Edit mode");
  });

  await test("proxy saveLayout() writes amap_layout, stamps amap_layout_at, clears _saveT, skips callWS, and MapCore.save() shows normal local toast", async () => {
    const origin = "http://192.168.0.111:8400";
    const env = loadAmapEnv({
      origin,
      storage: { amap_origin: origin + "/ham" }
    });
    const { MapCore, RestBridge } = env.exports;

    const toasts = [];
    const fakeCore = {
      states: {},
      L: { rooms: [{ id: "r1", name: "Renamed Room" }], lights: [] },
      ha: null,
      setBridge(b) {
        this.ha = b;
      },
      setConn() {},
      setStates() {},
      paint() {},
      toast(msg, warn) {
        toasts.push({ msg, warn: !!warn });
      }
    };

    const bridge = new RestBridge(fakeCore);
    // Let connect() resolve
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(bridge.isProxyBase(), true, "bridge should be in proxy mode");
    assert.strictEqual(bridge.token, null, "proxy mode must keep token null");
    assert.strictEqual(env.wsInstances.length, 0, "proxy mode must not open WebSocket");
    assert.strictEqual(bridge._pullTried, undefined, "pullLayout() should return early before setting _pullTried in proxy mode");

    // Simulate a stale pending timer and verify saveLayout clears it and does not call callWS
    let callWSInvoked = false;
    bridge.callWS = () => {
      callWSInvoked = true;
      return Promise.reject(new Error("websocket not connected"));
    };
    const fakeTimerId = env.timers.length + 999;
    const staleEntry = { id: fakeTimerId, fn: () => {}, ms: 1200, cleared: false };
    env.timers.push(staleEntry);
    bridge._saveT = fakeTimerId;

    const res = await bridge.saveLayout(fakeCore.L);
    assert.strictEqual(res && res.localOnly, true, "proxy saveLayout should resolve with localOnly marker");
    assert.strictEqual(staleEntry.cleared, true, "pending _saveT timer must be cleared");
    assert.strictEqual(bridge._saveT, null, "_saveT must be nulled");
    assert.strictEqual(callWSInvoked, false, "proxy saveLayout must skip callWS");

    const savedLayout = JSON.parse(env.localStorage.getItem("amap_layout"));
    assert.strictEqual(savedLayout.rooms[0].name, "Renamed Room", "amap_layout must be persisted");
    const stampedAt = parseInt(env.localStorage.getItem("amap_layout_at") || "0", 10);
    assert.ok(stampedAt > 0, "amap_layout_at must be stamped by saveLayout()");

    // Verify MapCore.save() shows normal (non-error) toast
    MapCore.prototype.save.call(fakeCore);
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(toasts.length, 1, "MapCore.save() should emit one toast");
    assert.strictEqual(toasts[0].warn, false, "proxy save toast must not be an error toast");
    assert.ok(/local/i.test(toasts[0].msg), "proxy save toast should indicate local save, got: " + toasts[0].msg);
  });

  await test("applySettings() preserves /ham and null token when #origin is blank in proxy mode", async () => {
    const origin = "http://192.168.0.111:8400";
    const env = loadAmapEnv({
      origin,
      storage: {
        amap_origin: origin + "/ham",
        hassTokens: JSON.stringify({ access_token: "browser-session-token" })
      }
    });
    const { RestBridge } = env.exports;

    const fakeCore = {
      states: {},
      L: { rooms: [], lights: [] },
      setBridge() {},
      setConn() {},
      setStates() {},
      paint() {},
      toast() {}
    };

    const bridge = new RestBridge(fakeCore);
    await new Promise((r) => setImmediate(r));
    env.fetchCalls.length = 0;

    bridge.applySettings({ origin: "", token: "should-not-attach", bmode: "transition" });
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(bridge.base, origin + "/ham", "blank origin in proxy mode must keep /ham base");
    assert.strictEqual(env.localStorage.getItem("amap_origin"), origin + "/ham", "amap_origin must stay set to /ham");
    assert.strictEqual(bridge.token, null, "token must stay null in proxy mode");
    assert.strictEqual(env.localStorage.getItem("amap_token"), null, "amap_token must be cleared in proxy mode");
    assert.strictEqual(env.localStorage.getItem("amap_bmode"), "transition", "bmode should be saved");

    assert.ok(env.fetchCalls.length >= 1, "applySettings should trigger reconnect fetch");
    assert.strictEqual(env.fetchCalls[0].url, origin + "/ham/api/states", "API requests must stay on /ham proxy");
    const hdrs = env.fetchCalls[0].init.headers || {};
    assert.strictEqual(hdrs.Authorization, undefined, "/ham proxy requests must not send Authorization header");
  });

  await test("applySettings() honors an explicit non-proxy origin, enables WS saves, and reconciles via pullLayout() using amap_layout_at", async () => {
    const origin = "http://192.168.0.111:8400";
    const directOrigin = "http://192.168.0.127:8123";
    const env = loadAmapEnv({
      origin,
      storage: { amap_origin: origin + "/ham" }
    });
    const { RestBridge } = env.exports;

    const toasts = [];
    const fakeCore = {
      states: {},
      L: { rooms: [{ id: "r1", name: "Local Newer Room" }], lights: [] },
      setBridge() {},
      setConn() {},
      setStates() {},
      paint() {},
      toast(msg, warn) {
        toasts.push({ msg, warn: !!warn });
      }
    };

    const bridge = new RestBridge(fakeCore);
    await new Promise((r) => setImmediate(r));

    // Save locally while in proxy mode so amap_layout and amap_layout_at are populated
    await bridge.saveLayout(fakeCore.L);
    const localAt = parseInt(env.localStorage.getItem("amap_layout_at") || "0", 10);
    assert.ok(localAt > 0, "amap_layout_at should be set before switching origins");

    // Spy on callWS to simulate an older server layout and verify reconciliation pushes local layout
    const wsCalls = [];
    bridge.callWS = async (type, extra) => {
      wsCalls.push({ type, extra });
      if (type === "lovelace/config") {
        const olderIso = new Date(localAt - 60000).toISOString();
        const content = JSON.stringify({
          __kind: RestBridge.STORE_MARK,
          at: olderIso,
          layout: { rooms: [{ id: "r1", name: "Old Server Room" }], lights: [] }
        });
        return { views: [{ cards: [{ type: "markdown", content }] }] };
      }
      return { ok: true };
    };

    bridge.applySettings({ origin: directOrigin + "/", token: "direct-tok-123", bmode: "instant" });
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(bridge.base, directOrigin, "explicit non-proxy origin must be honored");
    assert.strictEqual(bridge.isProxyBase(), false, "explicit non-proxy origin must disable proxy mode");
    assert.strictEqual(bridge.token, "direct-tok-123", "explicit non-proxy origin must use provided token");
    assert.strictEqual(env.localStorage.getItem("amap_origin"), directOrigin, "amap_origin should persist explicit origin");

    // pullLayout() should have run and fetched lovelace/config
    assert.ok(wsCalls.some((c) => c.type === "lovelace/config"), "pullLayout() should query lovelace/config on direct origin");
    assert.ok(toasts.some((t) => /pushed to Home Assistant/i.test(t.msg)), "newer local layout should be pushed to Home Assistant");

    // Trigger pending saveLayout debounce timer and confirm lovelace/config/save is sent
    const pendingSaveTimers = env.timers.filter((t) => !t.cleared && t.ms === 1200);
    assert.ok(pendingSaveTimers.length >= 1, "direct saveLayout should schedule 1200ms WS save timer");
    pendingSaveTimers[pendingSaveTimers.length - 1].fn();
    await new Promise((r) => setImmediate(r));
    assert.ok(wsCalls.some((c) => c.type === "lovelace/config/save"), "direct saveLayout should invoke lovelace/config/save");

    // Clearing origin again in the same proxy session reverts to /ham
    bridge.applySettings({ origin: "", token: "", bmode: "instant" });
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(bridge.base, origin + "/ham", "blanking origin later in proxy session should restore /ham");
    assert.strictEqual(bridge.token, null, "restoring /ham must clear token");
  });

  await test("Chrome 56 syntax guard: no optional chaining or nullish coalescing in deck/amap_es56.js", () => {
    // Strip strings/comments loosely or check specifically for ?. and ?? operators
    assert.strictEqual(/\?\.[A-Za-z_$]/.test(AMAP_SRC), false, "deck/amap_es56.js must not use optional chaining (?.)");
    assert.strictEqual(/[^?]\?\?[^?]/.test(AMAP_SRC), false, "deck/amap_es56.js must not use nullish coalescing (??)");
  });

  console.log(`\nAll ${passed} amap_es56 tests passed.`);
}

runTests().catch((err) => {
  console.error("TEST FAILED:", err);
  process.exit(1);
});
