import json
import os
import re
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _extract_main_script():
    with open(INDEX_HTML, "r", encoding="utf-8") as f:
        html = f.read()
    # Find the main inline <script> containing connect() and poll()
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
    for sc in scripts:
        if "function connect()" in sc and "function poll()" in sc:
            return sc
    raise AssertionError("Could not find main script block in deck/index.html")


def _run_node_harness(test_code):
    script = _extract_main_script()
    # Extract everything from line `var M=null` through `function loadField(){...}`
    # so we execute the exact production functions in a controlled Node VM.
    start_marker = "var M=null,ws=null"
    end_marker = '(function(){var bs=document.querySelectorAll("#fbar .tb");'
    s_idx = script.index(start_marker)
    e_idx = script.index(end_marker)
    prod_slice = script[s_idx:e_idx]

    # Stub out top-level boot/DOM side effects inside prod_slice by running in a
    # sandbox with mock DOM, timers, fetch, WebSocket, and localStorage.
    harness = r"""
const assert = require("assert");
const vm = require("vm");

function makeEl(id) {
  return {
    id: id || "",
    textContent: "",
    innerHTML: "",
    className: "",
    value: "",
    style: {},
    childNodes: [],
    classList: {
      toggle: function() {},
      remove: function() {},
      add: function() {}
    },
    getAttribute: function() { return null; },
    getBoundingClientRect: function() { return { left: 0, width: 1818, top: 0, height: 1010 }; },
    getContext: function() {
      return {
        fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", globalAlpha: 1,
        fillRect: function(){}, clearRect: function(){}, strokeRect: function(){},
        beginPath: function(){}, moveTo: function(){}, lineTo: function(){},
        closePath: function(){}, stroke: function(){}, fill: function(){},
        arc: function(){}, fillText: function(){}, drawImage: function(){},
        save: function(){}, restore: function(){}, rect: function(){}, clip: function(){}
      };
    },
    click: function() {},
    focus: function() {},
    addEventListener: function() {},
    removeEventListener: function() {}
  };
}

const els = {};
function getEl(id) {
  if (!els[id]) els[id] = makeEl(id);
  return els[id];
}

const storage = {};
const localStorageMock = {
  getItem: function(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
  setItem: function(k, v) { storage[k] = String(v); },
  removeItem: function(k) { delete storage[k]; }
};

let fakeNow = 1700000000000;
let nextTimerId = 1;
const timers = new Map();

function fakeSetTimeout(fn, ms) {
  const id = nextTimerId++;
  timers.set(id, { id, fn, at: fakeNow + (ms || 0), interval: null });
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
function fakeSetInterval(fn, ms) {
  // Ignore background UI intervals during deterministic transport tests
  return nextTimerId++;
}
function fakeClearInterval(id) {
  timers.delete(id);
}

function flushMicrotasks() {
  return new Promise(function(resolve) { setImmediate(resolve); });
}

async function advanceTime(ms) {
  const target = fakeNow + ms;
  while (true) {
    let soonest = null;
    for (const t of timers.values()) {
      if (t.at <= target && (!soonest || t.at < soonest.at)) {
        soonest = t;
      }
    }
    if (!soonest) break;
    timers.delete(soonest.id);
    fakeNow = soonest.at;
    soonest.fn();
    for (let i = 0; i < 6; i++) await flushMicrotasks();
  }
  fakeNow = target;
  for (let i = 0; i < 6; i++) await flushMicrotasks();
}

const wsInstances = [];
class MockWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0; // CONNECTING
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.closed = false;
    wsInstances.push(this);
  }
  open() {
    this.readyState = 1;
    if (this.onopen) this.onopen();
  }
  emitMessage(data) {
    if (this.onmessage) this.onmessage({ data: typeof data === "string" ? data : JSON.stringify(data) });
  }
  close() {
    this.readyState = 3;
    this.closed = true;
    if (this.onclose) this.onclose();
  }
}

const fetchCalls = [];
let fetchHandler = function(url) {
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};

function fakeFetch(url, init) {
  fetchCalls.push(url);
  return fetchHandler(url, init);
}

const DateProxy = function(...args) {
  if (args.length === 0) return new Date(fakeNow);
  return new Date(...args);
};
DateProxy.now = function() { return fakeNow; };
DateProxy.parse = Date.parse;
DateProxy.UTC = Date.UTC;
DateProxy.prototype = Date.prototype;

const sandbox = {
  console,
  Math,
  JSON,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Error,
  Promise,
  RegExp,
  parseInt,
  parseFloat,
  isNaN,
  encodeURIComponent,
  decodeURIComponent,
  Date: DateProxy,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: fakeSetInterval,
  clearInterval: fakeClearInterval,
  requestAnimationFrame: function() { return 1; },
  cancelAnimationFrame: function() {},
  addEventListener: function() {},
  innerWidth: 1920,
  innerHeight: 1200,
  location: { protocol: "http:", host: "127.0.0.1:8400", pathname: "/", search: "", hash: "" },
  localStorage: localStorageMock,
  WebSocket: MockWebSocket,
  fetch: fakeFetch,
  document: {
    getElementById: getEl,
    querySelector: function() { return makeEl(); },
    querySelectorAll: function() { return []; },
    addEventListener: function() {},
    createElement: function() { return makeEl(); },
    body: { className: "" },
    activeElement: null
  },
  // Stubs for functions defined later in deck/index.html
  fm: function() {},
  drawPresLedger: function() {},
  drawSigLab: function() {},
  loadPres: function() {},
  loadGraph: function() {},
  runCmd: function() {},
  drawVault: function() {}
};
sandbox.window = sandbox;
sandbox.window.deckToken = function() { return "test-tok"; };

const ctx = vm.createContext(sandbox);
// Prevent automatic connect() at boot inside prod_slice from running before test setup
const prodCode = __PROD_SLICE__.replace("renderActs();connect();", "renderActs();");
vm.runInContext(prodCode, ctx);

// Clear any boot timers scheduled during script init (e.g. /api/hist, drawACTLog, drawFPProv)
timers.clear();
fetchCalls.length = 0;

(async function main() {
  try {
    __TEST_CODE__
    console.log("ALL_OK");
  } catch (err) {
    console.error(err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
"""
    full_js = harness.replace("__PROD_SLICE__", json.dumps(prod_slice)).replace("__TEST_CODE__", test_code)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(full_js)
        tf_path = tf.name
    try:
        res = subprocess.run(
            ["node", tf_path],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or "ALL_OK" not in res.stdout:
            raise AssertionError(
                f"Node harness failed (rc={res.returncode})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
    finally:
        os.unlink(tf_path)


class TestTransportRecovery(unittest.TestCase):
    def test_ws_reconnect_after_poll_fallback(self):
        code = r"""
const stage2Ok = {
  state: { lte: "DIAG_LIVE_VIA_USB", wifi: "LIVE", ble: "LIVE", gnss: "STANDBY", rtl_sdr: "STANDBY", lte_cells: [] },
  watchdog: { alerts: [] },
  wifi: [{ bssid: "aa:bb:cc:dd:ee:01", ssid: "PatrolNet", mhz: 2437, chan: 6, rssi: -55, first: 1699999900, last: 1700000000 }]
};

fetchHandler = function(url) {
  if (url === "/api/stage2") {
    return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(stage2Ok); } });
  }
  if (url === "/api/wifi") {
    return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(stage2Ok.wifi); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};

// 1. Initial connect
sandbox.connect();
assert.strictEqual(wsInstances.length, 1);

// Calling connect() while CONNECTING must not open a parallel handshake
sandbox.connect();
assert.strictEqual(wsInstances.length, 1);

// 2. First WS drop -> retries after 2000ms, still not polling
wsInstances[0].close();
assert.strictEqual(sandbox.pollOn, undefined);
await advanceTime(2000);
assert.strictEqual(wsInstances.length, 2);

// 3. Second WS drop -> falls back to poll()
wsInstances[1].close();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.pollOn, 1);
assert.strictEqual(sandbox.TRANSPORT, "poll");
const stage2CountAfterEnter = fetchCalls.filter(u => u === "/api/stage2").length;
assert.strictEqual(stage2CountAfterEnter, 1);
const lastMsgDuringPoll = sandbox.lastMsg;
assert.ok(lastMsgDuringPoll > 0);

// 4. Advance 20000ms -> periodic WS reconnect probe fires
await advanceTime(20000);
assert.strictEqual(wsInstances.length, 3, "Expected periodic WS reconnect probe while polling");

// 5. Probe fails (ws.onclose) while polling -> must NOT zero lastMsg or spawn duplicate poll
const stage2BeforeProbeFail = fetchCalls.filter(u => u === "/api/stage2").length;
wsInstances[2].close();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.pollOn, 1);
assert.ok(sandbox.lastMsg > 0, "Failed WS probe must not zero lastMsg during active polling");
const stage2AfterProbeFail = fetchCalls.filter(u => u === "/api/stage2").length;
assert.strictEqual(stage2AfterProbeFail, stage2BeforeProbeFail, "Failed WS probe must not trigger duplicate /api/stage2 poll");

// 6. Advance another 20000ms -> second WS probe fires and succeeds (ws.onopen)
await advanceTime(20000);
assert.strictEqual(wsInstances.length, 4, "Expected subsequent WS probe after failed probe");
wsInstances[3].open();
assert.strictEqual(sandbox.pollOn, 0, "ws.onopen must clear pollOn");
assert.strictEqual(sandbox.TRANSPORT, "ws");

// 7. Advancing time after ws.onopen must trigger ZERO further /api/stage2 polls
const stage2AfterOpen = fetchCalls.filter(u => u === "/api/stage2").length;
await advanceTime(30000);
assert.strictEqual(fetchCalls.filter(u => u === "/api/stage2").length, stage2AfterOpen, "Poll timers must be cancelled on ws.onopen");

// 8. Invalid WS message ({} without state) must not overwrite M
const prevM = sandbox.M;
wsInstances[3].emitMessage({});
assert.strictEqual(sandbox.M, prevM, "WS message without state must not overwrite M");

// 9. Valid WS message updates M and LINK shows WS LIVE
wsInstances[3].emitMessage({
  state: { lte: "DIAG_LIVE_VIA_USB", wifi: "LIVE", lte_cells: [] },
  watchdog: { alerts: [] },
  wifi: stage2Ok.wifi
});
assert.ok(getEl("ribbon").innerHTML.indexOf("WS LIVE") >= 0);
"""
        _run_node_harness(code)

    def test_poll_preserves_cache_and_clears_cached_badge(self):
        code = r"""
const cachedM = {
  state: { lte: "DIAG_LIVE_VIA_USB", wifi: "LIVE", lte_cells: [] },
  watchdog: { alerts: [] },
  wifi: [{ bssid: "11:22:33:44:55:66", ssid: "CachedAP", mhz: 2412, chan: 1, rssi: -60, first: 1699999000, last: 1699999500 }]
};
localStorageMock.setItem("deck_swr_v1", JSON.stringify({ ts: fakeNow - 10000, M: cachedM, OCC: {}, PRES: 0, WATCH: {}, INS: null }));

assert.strictEqual(sandbox.loadCache(), true);
sandbox.render();
assert.strictEqual(sandbox.IS_CACHED, true);
assert.ok(getEl("sub").textContent.indexOf("CACHED ") === 0, "Expected CACHED prefix initially");

// 1. /api/stage2 returns HTTP 401 -> M and IS_CACHED must be preserved
fetchHandler = function(url) {
  if (url === "/api/stage2") {
    return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
  }
  return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
};
sandbox.poll();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.IS_CACHED, true, "HTTP 401 must preserve IS_CACHED");
assert.strictEqual(sandbox.M.wifi[0].ssid, "CachedAP", "HTTP 401 must preserve cached M");

// 2. /api/stage2 returns HTTP 500 -> M and IS_CACHED must be preserved
fetchHandler = function(url) {
  return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.reject(new Error("invalid json")); } });
};
await advanceTime(3000);
assert.strictEqual(sandbox.IS_CACHED, true, "HTTP 500 must preserve IS_CACHED");
assert.strictEqual(sandbox.M.wifi[0].ssid, "CachedAP", "HTTP 500 must preserve cached M");

// 3. /api/stage2 returns HTTP 200 with valid state, while /api/wifi returns HTTP 401
const freshStage2 = {
  state: { lte: "DIAG_LIVE_VIA_USB", wifi: "LIVE", lte_cells: [] },
  watchdog: { alerts: [] },
  wifi: [{ bssid: "aa:bb:cc:dd:ee:99", ssid: "FreshAP", mhz: 5180, chan: 36, rssi: -52, first: 1699999900, last: 1700000000 }]
};
fetchHandler = function(url) {
  if (url === "/api/stage2") {
    return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(freshStage2); } });
  }
  if (url === "/api/wifi") {
    return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
await advanceTime(3000);
assert.strictEqual(sandbox.IS_CACHED, false, "Valid /api/stage2 must clear IS_CACHED");
assert.strictEqual(sandbox.M.wifi[0].ssid, "FreshAP", "Failed /api/wifi must not overwrite M.wifi");
assert.strictEqual(getEl("sub").textContent.indexOf("CACHED"), -1, "CACHED prefix must be removed from #sub");
assert.ok(getEl("ribbon").innerHTML.indexOf("HTTP POLL") >= 0, "LINK ribbon must show HTTP POLL during active polling");

// Verify saveCache() persisted the fresh snapshot to deck_swr_v1
const saved = JSON.parse(localStorageMock.getItem("deck_swr_v1"));
assert.strictEqual(saved.M.wifi[0].ssid, "FreshAP", "saveCache() must persist fresh poll snapshot");
"""
        _run_node_harness(code)

    def test_load_field_retry_and_error_handling(self):
        code = r"""
// 1. HTTP 401 unauthorized -> resets FNEXT = 0 and shows readable error (not FIELD ERR: ?)
fetchHandler = function(url) {
  if (url === "/api/field") {
    return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.loadField();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.FNEXT, 0, "401 must reset FNEXT to 0");
assert.strictEqual(getEl("fstat").textContent, "FIELD ERR: unauthorized");

// 2. HTTP 500 with non-JSON body -> resets FNEXT = 0 and shows HTTP 500
fetchHandler = function(url) {
  if (url === "/api/field") {
    return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.reject(new Error("not json")); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.loadField();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.FNEXT, 0, "500 must reset FNEXT to 0");
assert.strictEqual(getEl("fstat").textContent, "FIELD ERR: HTTP 500");

// 3. Immediate recovery with HTTP 200 loads F
const validField = {
  mins: 1440,
  t1: fakeNow / 1000,
  keys: [{ k: "w:aa", kind: "wifi", mhz: 2437, label: "AP1", row: "...." }],
  evts: [],
  watch: []
};
fetchHandler = function(url) {
  if (url === "/api/field") {
    return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(validField); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.loadField();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.F.keys.length, 1);
assert.ok(sandbox.FNEXT > 0);
assert.ok(getEl("fstat").textContent.indexOf("FIELD: 1 EMITTERS") === 0);

// 4. After 61s, a 401 failure preserves F AND resets FNEXT = 0 so next call retries immediately
await advanceTime(61000);
fetchHandler = function(url) {
  if (url === "/api/field") {
    return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.loadField();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(sandbox.F.keys.length, 1, "Previously loaded F snapshot must be preserved");
assert.strictEqual(sandbox.FNEXT, 0, "Error must reset FNEXT = 0 even when F already exists");
assert.strictEqual(getEl("fstat").textContent, "FIELD ERR: unauthorized");

// Verify immediate retry actually fires fetch("/api/field") without 60s lockout
const fieldCallsBefore = fetchCalls.filter(u => u === "/api/field").length;
sandbox.loadField();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(fetchCalls.filter(u => u === "/api/field").length, fieldCallsBefore + 1);
"""
        _run_node_harness(code)

    def test_draw_fp_prov_checks_response_ok(self):
        code = r"""
// 1. HTTP 401 with no prior provenance -> clean error notice, no 'undefined'
fetchHandler = function(url) {
  if (url === "/api/field_prov") {
    return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.drawFPProv();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(getEl("fpProv").innerHTML.indexOf("undefined"), -1, "401 must not render undefined");
assert.ok(getEl("fpProv").innerHTML.indexOf("PROVENANCE UNAVAILABLE") >= 0);
assert.strictEqual(getEl("fpProvMeta").textContent, "PROVENANCE ERROR: unauthorized");

// 2. HTTP 500 with non-JSON body -> clean error notice, no 'undefined'
fetchHandler = function(url) {
  if (url === "/api/field_prov") {
    return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.reject(new Error("bad json")); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.drawFPProv();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(getEl("fpProv").innerHTML.indexOf("undefined"), -1, "500 must not render undefined");
assert.ok(getEl("fpProv").innerHTML.indexOf("HTTP 500") >= 0);

// 3. Valid HTTP 200 renders provenance
fetchHandler = function(url) {
  if (url === "/api/field_prov") {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: function() {
        return Promise.resolve({ fix_n: 3, streak: 0, nofix_n: 12, last_fix_ts: 1700000000, ring_n: 5, talk_n: 2, alerts_n: 1 });
      }
    });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.drawFPProv();
for (let i = 0; i < 6; i++) await flushMicrotasks();
const goodHtml = getEl("fpProv").innerHTML;
assert.ok(goodHtml.indexOf("FIXES <b>3</b>") >= 0);
assert.strictEqual(getEl("fpProvMeta").textContent, "GPS FIXES PROVEN");

// 4. Subsequent HTTP 401/500 preserves previously rendered valid provenance
fetchHandler = function(url) {
  if (url === "/api/field_prov") {
    return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.resolve({ ok: false, err: "db error" }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({}); } });
};
sandbox.drawFPProv();
for (let i = 0; i < 6; i++) await flushMicrotasks();
assert.strictEqual(getEl("fpProv").innerHTML, goodHtml, "Subsequent error must preserve valid provenance");
assert.strictEqual(getEl("fpProvMeta").textContent, "GPS FIXES PROVEN");
"""
        _run_node_harness(code)

    def test_es5_syntax_in_modified_sections(self):
        script = _extract_main_script()
        # Check the modified regions for ES6+ constructs (let/const/arrow/template literals)
        for start, end in [
            ("var TRANSPORT=", "setTimeout(function(){fetch(\"/api/hist\")"),
            ("var _fpProvLoaded=", "setInterval(drawFPProv,60000)"),
            ("function loadField(){", '(function(){var bs=document.querySelectorAll("#fbar .tb");'),
        ]:
            s_i = script.index(start)
            e_i = script.index(end)
            chunk = script[s_i:e_i]
            self.assertNotRegex(chunk, r"\b(let|const)\b", f"ES6 let/const found in {start}")
            self.assertNotIn("=>", chunk, f"ES6 arrow function found in {start}")
            self.assertNotIn("`", chunk, f"ES6 template literal found in {start}")


if __name__ == "__main__":
    unittest.main()
