#!/usr/bin/env node
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const INDEX_HTML_PATH = path.resolve(__dirname, "..", "deck", "index.html");
const HTML = fs.readFileSync(INDEX_HTML_PATH, "utf8");

function extractScripts(html) {
  const scripts = [];
  const re = /<script\b[^>]*>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(html)) !== null) {
    scripts.push(m[1]);
  }
  return scripts;
}

/**
 * Strip JS comments, regex literals (best-effort), and string literals so ES6+
 * keyword/operator checks operate only on code tokens.
 */
function stripStringsAndComments(code) {
  let out = "";
  let i = 0;
  const n = code.length;
  while (i < n) {
    const ch = code[i];
    const next = i + 1 < n ? code[i + 1] : "";
    // Line comment
    if (ch === "/" && next === "/") {
      i += 2;
      while (i < n && code[i] !== "\n") i++;
      out += "\n";
      continue;
    }
    // Block comment
    if (ch === "/" && next === "*") {
      i += 2;
      while (i + 1 < n && !(code[i] === "*" && code[i + 1] === "/")) i++;
      i += 2;
      out += " ";
      continue;
    }
    // Single or double quoted string
    if (ch === "'" || ch === '"') {
      const quote = ch;
      out += quote;
      i++;
      while (i < n) {
        if (code[i] === "\\") {
          i += 2;
          continue;
        }
        if (code[i] === quote) {
          out += quote;
          i++;
          break;
        }
        i++;
      }
      continue;
    }
    out += ch;
    i++;
  }
  return out;
}

function testES5Compliance() {
  const scripts = extractScripts(HTML);
  assert(scripts.length >= 1, "Expected at least one <script> block in deck/index.html");

  for (let idx = 0; idx < scripts.length; idx++) {
    const raw = scripts[idx];
    // Must parse cleanly as JS
    new vm.Script(raw, { filename: "deck/index.html#script" + idx });

    const code = stripStringsAndComments(raw);
    const forbidden = [
      ["let declaration", /\blet\s+[A-Za-z_$[{]/],
      ["const declaration", /\bconst\s+[A-Za-z_$[{]/],
      ["arrow function", /=>/],
      ["template literal", /`/],
      ["class declaration", /\bclass\s+[A-Za-z_$]/],
      ["spread/rest operator", /\.\.\.[A-Za-z_$]/],
      ["for..of loop", /\bfor\s*\([^;()]*\bof\b[^;()]*\)/],
      ["async function", /\basync\s+function\b/],
      ["await keyword", /\bawait\s+[A-Za-z_$(]/],
      ["legacy window.WCL flag", /\bwindow\.WCL\b/],
      ["legacy window.pollOn flag", /\bwindow\.pollOn\b/],
    ];
    for (const [label, re] of forbidden) {
      const match = code.match(re);
      assert(!match, `Found forbidden ES6+/legacy syntax (${label}): ${match && match[0]}`);
    }
  }
}

function makeFakeElement(id) {
  const ctx2d = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    globalAlpha: 1,
    fillRect() {},
    clearRect() {},
    strokeRect() {},
    beginPath() {},
    moveTo() {},
    lineTo() {},
    arc() {},
    stroke() {},
    fill() {},
    fillText() {},
    drawImage() {},
    save() {},
    restore() {},
    translate() {},
    rotate() {},
    scale() {},
    setLineDash() {},
    measureText() {
      return { width: 10 };
    },
  };
  return {
    id: id || "",
    textContent: "",
    innerHTML: "",
    className: "",
    value: "",
    width: 1920,
    height: 1200,
    style: {},
    childNodes: [],
    parentNode: null,
    classList: {
      add() {},
      remove() {},
      toggle() {},
      contains() {
        return false;
      },
    },
    getAttribute() {
      return null;
    },
    setAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    getContext() {
      return ctx2d;
    },
    click() {},
    focus() {},
  };
}

function createSandbox(opts) {
  opts = opts || {};
  let nowMs = opts.startNowMs || 1700000000000;
  let nextTimerId = 1;
  const timers = new Map();

  function FakeDate(...args) {
    if (args.length === 0) return new Date(nowMs);
    return new Date(...args);
  }
  FakeDate.now = function () {
    return nowMs;
  };
  FakeDate.parse = Date.parse;
  FakeDate.UTC = Date.UTC;
  FakeDate.prototype = Date.prototype;

  function fakeSetTimeout(fn, delay) {
    const id = nextTimerId++;
    timers.set(id, {
      id,
      fn,
      delay: Math.max(0, Number(delay) || 0),
      runAt: nowMs + Math.max(0, Number(delay) || 0),
      interval: null,
    });
    return id;
  }

  function fakeClearTimeout(id) {
    timers.delete(id);
  }

  function fakeSetInterval(fn, delay) {
    const id = nextTimerId++;
    const d = Math.max(1, Number(delay) || 1);
    timers.set(id, {
      id,
      fn,
      delay: d,
      runAt: nowMs + d,
      interval: d,
    });
    return id;
  }

  function fakeClearInterval(id) {
    timers.delete(id);
  }

  function flushMicrotasks() {
    return new Promise((resolve) => setImmediate(resolve));
  }

  async function advanceTime(ms) {
    const target = nowMs + ms;
    while (true) {
      let nextTimer = null;
      for (const t of timers.values()) {
        if (t.runAt <= target) {
          if (!nextTimer || t.runAt < nextTimer.runAt || (t.runAt === nextTimer.runAt && t.id < nextTimer.id)) {
            nextTimer = t;
          }
        }
      }
      if (!nextTimer) {
        nowMs = target;
        await flushMicrotasks();
        break;
      }
      nowMs = nextTimer.runAt;
      if (nextTimer.interval !== null) {
        nextTimer.runAt = nowMs + nextTimer.interval;
      } else {
        timers.delete(nextTimer.id);
      }
      nextTimer.fn();
      await flushMicrotasks();
    }
  }

  const elements = new Map();
  function getEl(id) {
    if (!elements.has(id)) elements.set(id, makeFakeElement(id));
    return elements.get(id);
  }

  const storage = new Map();
  if (opts.initialCache) {
    storage.set("deck_swr_v1", JSON.stringify(opts.initialCache));
  }
  const localStorage = {
    getItem(k) {
      return storage.has(k) ? storage.get(k) : null;
    },
    setItem(k, v) {
      storage.set(k, String(v));
    },
    removeItem(k) {
      storage.delete(k);
    },
  };

  const wsCreated = [];
  class FakeWebSocket {
    constructor(url) {
      if (opts.throwOnWs && opts.throwOnWs()) {
        throw new Error("WS blocked");
      }
      this.url = url;
      this.readyState = 0; // CONNECTING
      this.createdAt = nowMs;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      wsCreated.push(this);
    }
    emitOpen() {
      this.readyState = 1; // OPEN
      if (this.onopen) this.onopen({});
    }
    emitMessage(payload) {
      this.readyState = 1;
      const data = typeof payload === "string" ? payload : JSON.stringify(payload);
      if (this.onmessage) this.onmessage({ data });
    }
    emitClose() {
      this.readyState = 3; // CLOSED
      if (this.onclose) this.onclose({});
    }
    close() {
      this.emitClose();
    }
  }

  const fetchCalls = [];
  let stage2Handler =
    opts.stage2Handler ||
    function () {
      return Promise.resolve({
        ok: true,
        status: 200,
        json() {
          return Promise.resolve(samplePayload(nowMs));
        },
      });
    };

  function fakeFetch(url) {
    fetchCalls.push({ url, at: nowMs });
    if (url === "/api/stage2") {
      return stage2Handler(nowMs);
    }
    if (url === "/api/wifi") {
      return Promise.resolve({
        ok: true,
        status: 200,
        json() {
          return Promise.resolve(samplePayload(nowMs).wifi);
        },
      });
    }
    // Background secondary endpoints no-op cleanly
    return Promise.resolve({
      ok: true,
      status: 200,
      json() {
        return Promise.resolve({});
      },
    });
  }

  const doc = {
    body: makeFakeElement("body"),
    activeElement: null,
    getElementById: getEl,
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    createElement(tag) {
      return makeFakeElement(tag);
    },
    addEventListener() {},
    removeEventListener() {},
  };

  const sandbox = {
    console,
    Math,
    JSON,
    Object,
    Array,
    String,
    Number,
    Boolean,
    Error,
    RegExp,
    parseInt,
    parseFloat,
    isNaN,
    isFinite,
    encodeURIComponent,
    decodeURIComponent,
    Date: FakeDate,
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    setInterval: fakeSetInterval,
    clearInterval: fakeClearInterval,
    requestAnimationFrame() {
      return 1;
    },
    cancelAnimationFrame() {},
    innerWidth: 1920,
    innerHeight: 1200,
    location: { protocol: "http:", host: "127.0.0.1:8400", href: "http://127.0.0.1:8400/" },
    navigator: { userAgent: "Mozilla/5.0 (Linux; Android 11) Chrome/56.0.2924.87" },
    document: doc,
    localStorage,
    WebSocket: FakeWebSocket,
    fetch: fakeFetch,
    addEventListener() {},
    removeEventListener() {},
    AudioContext: undefined,
    webkitAudioContext: undefined,
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;

  const scripts = extractScripts(HTML);
  const ctx = vm.createContext(sandbox);
  for (const s of scripts) {
    vm.runInContext(s, ctx);
  }

  // Wrap render() to count invocations
  let renderCount = 0;
  const origRender = ctx.render;
  ctx.render = function () {
    renderCount++;
    return origRender.apply(this, arguments);
  };

  return {
    ctx,
    getEl,
    storage,
    wsCreated,
    fetchCalls,
    timers,
    advanceTime,
    flushMicrotasks,
    getNow: () => nowMs,
    getRenderCount: () => renderCount,
    resetRenderCount: () => {
      renderCount = 0;
    },
    setStage2Handler: (fn) => {
      stage2Handler = fn;
    },
  };
}

function samplePayload(nowMs, extra) {
  const nowS = Math.floor(nowMs / 1000);
  const base = {
    state: {
      lte: "DIAG_LIVE_VIA_USB",
      lte_diag_bytes: 20480,
      wifi: "LIVE",
      wifi_networks: 1,
      ble: "STANDBY",
      gnss: "STANDBY",
      rtl_sdr: "STANDBY",
      lte_cells: [],
    },
    watchdog: { alerts: [], rules_active: ["NEW_BSSID"] },
    wifi: [
      {
        bssid: "aa:bb:cc:dd:ee:01",
        ssid: "TEST_AP",
        mhz: 2437,
        chan: 6,
        rssi: -58,
        first: nowS - 120,
        last: nowS,
      },
    ],
    ring: [],
    phy: { last_rssi: -62, vals: [-65, -62] },
    ha_ts: nowS - 5,
  };
  if (extra && extra.alerts) {
    base.watchdog.alerts = extra.alerts;
  }
  return base;
}

function getLinkRibbonItem(html) {
  const m = html.match(/<div class="rb-item ([^"]+)"><i class="led"><\/i><span class="rb-k">LINK<\/span><span class="rb-v">([^<]+)<\/span>/);
  assert(m, `Could not find LINK ribbon item in: ${html}`);
  return { cls: m[1], label: m[2] };
}

async function testSilentOutageAndRecovery() {
  const sb = createSandbox();
  assert.strictEqual(sb.wsCreated.length, 1, "Expected 1 initial WebSocket");
  const sock = sb.wsCreated[0];
  sock.emitOpen();
  sock.emitMessage(samplePayload(sb.getNow()));
  await sb.flushMicrotasks();

  assert.strictEqual(sb.ctx.TRANSPORT.state, "WS_LIVE");
  assert(sb.getEl("sub").textContent.startsWith("CONTACTS LIVE"), `Expected CONTACTS LIVE, got: ${sb.getEl("sub").textContent}`);
  assert.strictEqual(sb.getEl("light").className, "");
  let link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "WS LIVE");
  assert.strictEqual(link.cls, "st-live");

  sb.resetRenderCount();

  // Advance 19 seconds: should remain WS_LIVE with zero staleness re-renders
  await sb.advanceTime(19000);
  assert.strictEqual(sb.ctx.TRANSPORT.state, "WS_LIVE");
  assert(sb.getEl("sub").textContent.startsWith("CONTACTS LIVE"));

  // Advance 6 more seconds (total 25s silent outage): must flip to LINK DOWN + STALE (non-live LED)
  await sb.advanceTime(6000);
  assert.strictEqual(sb.ctx.TRANSPORT.state, "STALE");
  assert(sb.getEl("sub").textContent.startsWith("LINK DOWN"), `Expected LINK DOWN, got: ${sb.getEl("sub").textContent}`);
  assert.strictEqual(sb.getEl("light").className, "alert");
  link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "STALE");
  assert.strictEqual(link.cls, "st-sb");

  // Advance to 60s total silent outage; verify tickClock does NOT rebuild DOM at 1 Hz
  await sb.advanceTime(35000);
  assert.strictEqual(sb.ctx.TRANSPORT.state, "STALE");
  assert(sb.getRenderCount() <= 5, `Expected throttled renders during 60s outage, got ${sb.getRenderCount()}`);

  // Resume live WS frames -> must return to WS LIVE and CONTACTS LIVE
  sock.emitMessage(samplePayload(sb.getNow()));
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.state, "WS_LIVE");
  assert(sb.getEl("sub").textContent.startsWith("CONTACTS LIVE"));
  assert.strictEqual(sb.getEl("light").className, "");
  link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "WS LIVE");
  assert.strictEqual(link.cls, "st-live");
}

async function testPollFallbackBackoffAndWsRecovery() {
  const sb = createSandbox();
  // First establish live state so we verify onclose immediately clears CONTACTS LIVE
  const ws0 = sb.wsCreated[0];
  ws0.emitOpen();
  ws0.emitMessage(samplePayload(sb.getNow()));
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.state, "WS_LIVE");

  // 1st WS close -> immediate OFFLINE + LINK DOWN
  ws0.emitClose();
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.state, "OFFLINE");
  assert(sb.getEl("sub").textContent.startsWith("LINK DOWN"), `Expected LINK DOWN on 1st close, got: ${sb.getEl("sub").textContent}`);
  assert.strictEqual(sb.getEl("light").className, "alert");
  let link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "LINK DOWN");
  assert.strictEqual(link.cls, "st-sb");

  // Advance 2s -> 2nd WS created
  await sb.advanceTime(2000);
  assert.strictEqual(sb.wsCreated.length, 2);
  const ws1 = sb.wsCreated[1];

  // 2nd WS close -> enters HTTP polling immediately and schedules WS probes
  const stage2Before = sb.fetchCalls.filter((c) => c.url === "/api/stage2").length;
  ws1.emitClose();
  await sb.flushMicrotasks();

  const stage2After = sb.fetchCalls.filter((c) => c.url === "/api/stage2").length;
  assert.strictEqual(stage2After, stage2Before + 1, "Expected immediate /api/stage2 poll after 2nd WS close");
  assert.strictEqual(sb.ctx.TRANSPORT.state, "HTTP_POLL");
  assert.strictEqual(sb.ctx.TRANSPORT.polling, true);
  link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "HTTP POLL");
  assert.strictEqual(link.cls, "st-live");

  // Verify capped exponential backoff probe timings: 2s, 4s, 8s, 16s, 30s, 30s
  const expectedDelays = [2000, 4000, 8000, 16000, 30000, 30000];
  let prevCloseAt = sb.getNow();
  for (let i = 0; i < expectedDelays.length; i++) {
    const beforeCount = sb.wsCreated.length;
    await sb.advanceTime(expectedDelays[i] - 1);
    assert.strictEqual(sb.wsCreated.length, beforeCount, `Probe ${i} fired too early`);
    await sb.advanceTime(1);
    assert.strictEqual(sb.wsCreated.length, beforeCount + 1, `Probe ${i} did not fire at ${expectedDelays[i]}ms`);
    const probeSock = sb.wsCreated[sb.wsCreated.length - 1];
    assert.strictEqual(probeSock.createdAt - prevCloseAt, expectedDelays[i]);

    // Close probe without delivering a frame; healthy HTTP_POLL must remain intact
    probeSock.emitClose();
    await sb.flushMicrotasks();
    prevCloseAt = sb.getNow();
    assert.strictEqual(sb.ctx.TRANSPORT.state, "HTTP_POLL", "Failed WS probe must not clobber healthy HTTP_POLL");
  }

  // Next probe (30s) opens, does NOT cancel polling until a live frame arrives
  await sb.advanceTime(30000);
  const recSock = sb.wsCreated[sb.wsCreated.length - 1];
  recSock.emitOpen();
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.polling, true, "Polling should remain active until WS delivers a live frame");

  // Now deliver live WS frame -> must cancel polling and return to WS LIVE
  recSock.emitMessage(samplePayload(sb.getNow()));
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.state, "WS_LIVE");
  assert.strictEqual(sb.ctx.TRANSPORT.polling, false);
  assert.strictEqual(sb.ctx.TRANSPORT.pollTimer, null);
  link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "WS LIVE");
  assert.strictEqual(link.cls, "st-live");

  const pollsAfterRecovery = sb.fetchCalls.filter((c) => c.url === "/api/stage2").length;
  await sb.advanceTime(15000);
  const pollsLater = sb.fetchCalls.filter((c) => c.url === "/api/stage2").length;
  assert.strictEqual(pollsLater, pollsAfterRecovery, "No /api/stage2 polls should fire after WS recovery");
}

async function testPollErrorTransitionsImmediately() {
  const sb = createSandbox();
  // Drop WS twice to enter HTTP_POLL
  sb.wsCreated[0].emitClose();
  await sb.advanceTime(2000);
  sb.wsCreated[1].emitClose();
  await sb.flushMicrotasks();
  assert.strictEqual(sb.ctx.TRANSPORT.state, "HTTP_POLL");
  assert(sb.getEl("sub").textContent.startsWith("CONTACTS LIVE"));

  // Next poll fails with network error
  sb.setStage2Handler(() => Promise.reject(new Error("network down")));
  await sb.advanceTime(3000);
  await sb.flushMicrotasks();

  assert.strictEqual(sb.ctx.TRANSPORT.state, "OFFLINE");
  assert(sb.getEl("sub").textContent.startsWith("LINK DOWN"), `Expected LINK DOWN on poll error, got: ${sb.getEl("sub").textContent}`);
  assert.strictEqual(sb.getEl("light").className, "alert");
  const link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "LINK DOWN");
  assert.strictEqual(link.cls, "st-sb");
}

async function testCacheBootToLiveHttpPollWithAlert() {
  const startNow = 1700000000000;
  const cachedTs = startNow - 180000; // 3 minutes old
  const cachedPayload = samplePayload(cachedTs);

  const sb = createSandbox({
    startNowMs: startNow,
    initialCache: { ts: cachedTs, M: cachedPayload, OCC: {}, PRES: 0, WATCH: {}, INS: null },
    stage2Handler: (nowMs) => {
      const freshAlertTs = new Date(nowMs - 10000).toISOString();
      return Promise.resolve({
        ok: true,
        status: 200,
        json() {
          return Promise.resolve(
            samplePayload(nowMs, {
              alerts: [{ ts: freshAlertTs, rule: "EVIL_TWIN", sev: "HIGH", data: "TEST_AP" }],
            })
          );
        },
      });
    },
  });

  // Booted from cache
  assert.strictEqual(sb.ctx.IS_CACHED, true);
  assert(sb.getEl("sub").textContent.startsWith("CACHED "), `Expected CACHED header, got: ${sb.getEl("sub").textContent}`);
  let link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "CACHED");
  assert.strictEqual(link.cls, "st-sb");

  // Drop WS twice to trigger fallback HTTP poll
  sb.wsCreated[0].emitClose();
  await sb.advanceTime(2000);
  sb.wsCreated[1].emitClose();
  await sb.flushMicrotasks();

  // First live HTTP poll must clear IS_CACHED, persist snapshot via saveCache, label HTTP POLL, and surface ALERT ACTIVE
  assert.strictEqual(sb.ctx.IS_CACHED, false);
  assert.strictEqual(sb.ctx.TRANSPORT.state, "HTTP_POLL");
  assert(sb.getEl("sub").textContent.startsWith("ALERT ACTIVE"), `Expected ALERT ACTIVE, got: ${sb.getEl("sub").textContent}`);
  assert.strictEqual(sb.getEl("light").className, "alert");
  link = getLinkRibbonItem(sb.getEl("ribbon").innerHTML);
  assert.strictEqual(link.label, "HTTP POLL");
  assert.strictEqual(link.cls, "st-live");

  const savedRaw = sb.storage.get("deck_swr_v1");
  assert(savedRaw, "Expected deck_swr_v1 in localStorage");
  const saved = JSON.parse(savedRaw);
  assert(saved.ts >= startNow + 2000, `Expected updated cache timestamp, got ${saved.ts}`);
  assert.strictEqual(saved.M.watchdog.alerts.length, 1);
  assert.strictEqual(saved.M.watchdog.alerts[0].rule, "EVIL_TWIN");
}

async function testSingleFlightAndNoDuplicateSocketsOrPollLoops() {
  let pendingResolve = null;
  let inFlightCount = 0;
  let maxInFlight = 0;

  const sb = createSandbox();

  // Calling connect() repeatedly while a socket is already CONNECTING must not spawn duplicate sockets
  sb.ctx.connect();
  sb.ctx.connect();
  assert.strictEqual(sb.wsCreated.length, 1, "connect() must not spawn duplicate WebSocket while one is CONNECTING");

  // Drop first WS and advance 2000ms (past boot overlay's 250ms one-shot fetch)
  sb.wsCreated[0].emitClose();
  await sb.advanceTime(2000);
  await sb.flushMicrotasks();

  // Now install a deferred /api/stage2 handler to verify single-flight polling
  sb.setStage2Handler((nowMs) => {
    inFlightCount++;
    if (inFlightCount > maxInFlight) maxInFlight = inFlightCount;
    return new Promise((resolve) => {
      pendingResolve = () => {
        inFlightCount--;
        resolve({
          ok: true,
          status: 200,
          json() {
            return Promise.resolve(samplePayload(nowMs));
          },
        });
      };
    });
  });

  // 2nd WS close triggers enterPolling() -> single /api/stage2 request
  sb.wsCreated[1].emitClose();
  await sb.flushMicrotasks();

  // While /api/stage2 is in flight, redundant poll() and enterPolling() calls must be ignored
  sb.ctx.poll();
  sb.ctx.poll();
  sb.ctx.enterPolling();
  assert.strictEqual(maxInFlight, 1, "Must never have concurrent /api/stage2 requests in flight");

  // Resolve in-flight poll
  pendingResolve();
  await sb.flushMicrotasks();
  assert.strictEqual(inFlightCount, 0);

  // Rapid drop/reconnect cycle should never leave multiple active sockets
  const probe = sb.wsCreated[sb.wsCreated.length - 1];
  assert(probe.readyState === 3 || sb.ctx.TRANSPORT.ws === null || sb.ctx.TRANSPORT.ws === probe);
  const openSockets = sb.wsCreated.filter((s) => s.readyState === 0 || s.readyState === 1);
  assert(openSockets.length <= 1, `Expected at most 1 active WS, found ${openSockets.length}`);
}

async function main() {
  const tests = [
    ["testES5Compliance", testES5Compliance],
    ["testSilentOutageAndRecovery", testSilentOutageAndRecovery],
    ["testPollFallbackBackoffAndWsRecovery", testPollFallbackBackoffAndWsRecovery],
    ["testPollErrorTransitionsImmediately", testPollErrorTransitionsImmediately],
    ["testCacheBootToLiveHttpPollWithAlert", testCacheBootToLiveHttpPollWithAlert],
    ["testSingleFlightAndNoDuplicateSocketsOrPollLoops", testSingleFlightAndNoDuplicateSocketsOrPollLoops],
  ];

  const filter = process.argv[2] || "";
  for (const [name, fn] of tests) {
    if (filter && name !== filter) continue;
    await fn();
    console.log("PASS " + name);
  }
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
