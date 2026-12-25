#!/usr/bin/env python3
"""Node vm regression tests for shared ES5 deckFetchJson helper and migrated fetchers."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start == -1:
        raise AssertionError("Missing start marker in deck/index.html: %r" % (start_marker,))
    end = html.find(end_marker, start)
    if end == -1:
        raise AssertionError("Missing end marker in deck/index.html: %r" % (end_marker,))
    return html[start:end]


def _extract_sources(html):
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    if not esc_m:
        raise AssertionError("Failed to extract esc() from deck/index.html")
    fmtdur_m = re.search(r"function fmtDur\(sec\)\{[\s\S]*?\nfunction ago\(ts\)\{[^\n]+\}", html)
    if not fmtdur_m:
        raise AssertionError("Failed to extract fmtDur()/ago() from deck/index.html")
    fmtdwell_m = re.search(r"function fmtDwell\(s\)\{[^\n]+\}", html)
    if not fmtdwell_m:
        raise AssertionError("Failed to extract fmtDwell() from deck/index.html")

    return {
        "esc": esc_m.group(0),
        "fmtdur": fmtdur_m.group(0),
        "fmtdwell": fmtdwell_m.group(0),
        "helper": _extract_block(html, "var _LAST_FETCH={};", "\nvar _HUD_SVG_NS="),
        "refresh": _extract_block(html, "function refreshStaleEndpoints(v){", "\nfunction setView(v){"),
        "connect_poll_hist": _extract_block(html, "function connect(){", "\nsetTimeout(function(){if(!document.hidden&&(VIEW===\"hud\""),
        "ins_fm_est": _extract_block(html, "var WATCH={},", "\nsetInterval(function(){if(!document.hidden&&VIEW===\"hud\")fetchEST();}"),
        "heat": _extract_block(html, "var _HEAT_DATA=null;", "\nsetInterval(function(){if(!document.hidden&&VIEW===\"wifi\")drawHeat();}"),
        "fp": _extract_block(html, "function _fpErr(err){", "\nsetInterval(function(){if(!document.hidden&&VIEW===\"wifi\")drawFP();}"),
        "lte_acks": _extract_block(html, "var _LTE_TRUTH_DATA=null;", "\n(function(){var ab=document.getElementById(\"alrBox\")"),
        "pres_ledger": _extract_block(html, "function drawPresLedger(){", "\nfunction drawSigLab("),
        "draw_fx2": _extract_block(html, "function drawFx2(){", "\nvar _hudOccSlots=null;"),
        "load_pres": _extract_block(html, "function loadPres(){", "\n// ================= W4"),
    }


def _run_node_vm(code_blocks, scenario_js):
    runner = r"""
var vm = require("vm");

var unhandledRejections = [];
process.on("unhandledRejection", function(reason) {
  unhandledRejections.push(String(reason));
});

var _elements = {};
function makeEl(id) {
  var _inner = "";
  var _text = "";
  var el = {
    id: id,
    width: 600,
    height: 200,
    style: {},
    onclick: null,
    get innerHTML() { return _inner; },
    set innerHTML(v) {
      _inner = String(v);
      _text = _inner.replace(/<[^>]*>/g, "");
    },
    get textContent() { return _text; },
    set textContent(v) {
      _text = String(v);
      _inner = _text;
    },
    getContext: function() {
      return {
        clearRect: function() {},
        fillRect: function() {},
        fillText: function() {},
        beginPath: function() {},
        moveTo: function() {},
        lineTo: function() {},
        stroke: function() {},
        setTransform: function() {},
        fillStyle: "",
        strokeStyle: "",
        lineWidth: 1,
        font: "",
        textAlign: "left"
      };
    }
  };
  _elements[id] = el;
  return el;
}

var fetchCalls = [];
var fetchQueue = [];
var fetchHandler = null;
var toasts = [];
var renderCalls = 0;
var saveCacheCalls = [];
var localStorageMap = {};
var estateCalls = [];
var wsInstances = [];
var scheduledTimers = [];

function queueResponse(spec) {
  fetchQueue.push(spec);
}

function mockFetch(url, init) {
  fetchCalls.push({ url: url, init: init || null });
  if (fetchHandler) {
    return fetchHandler(url, init);
  }
  var spec = fetchQueue.shift();
  if (!spec) {
    return Promise.reject(new Error("unexpected fetch: " + url));
  }
  if (spec.syncThrow) {
    throw new Error(spec.syncThrow);
  }
  if (spec.promise) {
    return spec.promise;
  }
  if (spec.networkError) {
    return Promise.reject(new Error(spec.networkError));
  }
  return Promise.resolve({
    ok: !!spec.ok,
    status: spec.status != null ? spec.status : (spec.ok ? 200 : 500),
    json: function() {
      if (spec.badJson) {
        return Promise.reject(new SyntaxError("Unexpected token < in JSON"));
      }
      return Promise.resolve(spec.body);
    }
  });
}

function MockWebSocket(url) {
  this.url = url;
  this.readyState = 1;
  this.close = function() { this.readyState = 3; };
  wsInstances.push(this);
}

var ctx = {
  console: console,
  Date: Date,
  Math: Math,
  Array: Array,
  Object: Object,
  Number: Number,
  String: String,
  Boolean: Boolean,
  JSON: JSON,
  Error: Error,
  TypeError: TypeError,
  SyntaxError: SyntaxError,
  Promise: Promise,
  isFinite: isFinite,
  encodeURIComponent: encodeURIComponent,
  setTimeout: function(fn, ms) { scheduledTimers.push({ fn: fn, ms: ms }); return scheduledTimers.length; },
  clearTimeout: function() {},
  setInterval: function() { return 1; },
  clearInterval: function() {},
  location: { protocol: "http:", host: "127.0.0.1:8400" },
  document: {
    hidden: false,
    getElementById: function(id) { return _elements[id] || null; },
    querySelector: function() { return null; }
  },
  localStorage: {
    getItem: function(k) { return Object.prototype.hasOwnProperty.call(localStorageMap, k) ? localStorageMap[k] : null; },
    setItem: function(k, v) { localStorageMap[k] = String(v); }
  },
  WebSocket: MockWebSocket,
  fetch: mockFetch,
  $: function(id) { return _elements[id] || null; },
  makeEl: makeEl,
  queueResponse: queueResponse,
  setFetchHandler: function(fn) { fetchHandler = fn; },
  fetchCalls: fetchCalls,
  toasts: toasts,
  toast: function(msg) { toasts.push(String(msg)); },
  estateCalls: estateCalls,
  A11Y: {
    setEstate: function(el, txt, st) { estateCalls.push({ id: el ? el.id : null, txt: txt, st: st }); },
    renderWfLegend: function() {},
    renderHeatLegend: function() {},
    renderPresLegend: function() {},
    densityStep: function() { return 1; },
    rssiTier: function() { return { idx: 1, height: 0.5 }; },
    getWfPattern: function() { return "#2dccd3"; }
  },
  M: null,
  HIST: null,
  VIEW: "hud",
  NOW: Date.now(),
  IS_CACHED: false,
  lastMsg: 0,
  ws: null,
  _wsPaused: false,
  _wsRetryT: 0,
  _pollT: 0,
  F: null,
  FNEXT: 0,
  wsInstances: wsInstances,
  localStorageMap: localStorageMap,
  saveCacheCalls: saveCacheCalls,
  saveCache: function() {
    saveCacheCalls.push(ctx.M ? JSON.parse(JSON.stringify(ctx.M)) : null);
  },
  render: function() { renderCalls++; },
  getRenderCalls: function() { return renderCalls; },
  openDrawer: function() {},
  drawSigLab: function() {},
  loadGraph: function() {},
  drawFPProv: function() {},
  loadField: function() {},
  flushMicrotasks: function() {
    return new Promise(function(resolve) { setTimeout(resolve, 15); });
  },
  getUnhandledRejections: function() { return unhandledRejections.slice(); },
  finish: function(obj) {
    setTimeout(function() {
      obj._unhandledRejections = unhandledRejections.slice();
      process.stdout.write(JSON.stringify(obj));
    }, 20);
  }
};
ctx.window = ctx;

vm.createContext(ctx);
var sources = %s;
for (var i = 0; i < sources.length; i++) {
  vm.runInContext(sources[i], ctx);
}
vm.runInContext(%s, ctx);
""" % (
        json.dumps(code_blocks),
        json.dumps(scenario_js),
    )

    proc = subprocess.run(
        ["node", "-e", runner],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "Node vm script failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.returncode, proc.stdout, proc.stderr)
        )
    return json.loads(proc.stdout.strip())


class TestFetchJsonGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.src = _extract_sources(cls.html)

    def test_es5_compliance_and_full_script_syntax(self):
        combined = "\n".join(
            [
                self.src["helper"],
                self.src["refresh"],
                self.src["connect_poll_hist"],
                self.src["ins_fm_est"],
                self.src["heat"],
                self.src["fp"],
                self.src["lte_acks"],
                self.src["pres_ledger"],
                self.src["load_pres"],
            ]
        )
        # Strip comments and string literals before scanning for ES6+ syntax
        stripped = re.sub(
            r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
            " ",
            combined,
        )
        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"\bclass\b", "class"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
            (r"\.\.\.", "spread/rest"),
        ]
        for pat, label in es6_patterns:
            self.assertIsNone(
                re.search(pat, stripped),
                "Non-ES5 construct (%s) found in migrated fetchers" % label,
            )

        # Syntax check the entire main inline <script> of deck/index.html
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.DOTALL)
        main_script = max(scripts, key=len)
        proc = subprocess.run(
            ["node", "--check"],
            input=main_script,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, "node --check failed: %s" % proc.stderr)

    def test_deck_fetch_json_errors_staleness_and_dedupe(self):
        scenario = r"""
(function() {
  var out = {};
  _LAST_FETCH.demo = 123456;

  // 1. HTTP 401 resets _LAST_FETCH.demo to 0
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  deckFetchJson("/api/demo", { staleKey: "demo" }).then(function() {
    out.http401 = { unexpected: true };
  }, function(err) {
    out.http401 = { kind: err.kind, status: err.status, lastFetch: _LAST_FETCH.demo };
  }).then(function() {
    // 2. HTTP 500
    _LAST_FETCH.demo = 999;
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    return deckFetchJson("/api/demo", { staleKey: "demo" }).then(function() {
      out.http500 = { unexpected: true };
    }, function(err) {
      out.http500 = { kind: err.kind, status: err.status, lastFetch: _LAST_FETCH.demo };
    });
  }).then(function() {
    // 3. Malformed JSON on HTTP 200
    _LAST_FETCH.demo = 999;
    queueResponse({ ok: true, status: 200, badJson: true });
    return deckFetchJson("/api/demo", { staleKey: "demo" }).then(function() {
      out.badJson = { unexpected: true };
    }, function(err) {
      out.badJson = { kind: err.kind, lastFetch: _LAST_FETCH.demo };
    });
  }).then(function() {
    // 4. Error envelope on HTTP 200
    _LAST_FETCH.demo = 999;
    queueResponse({ ok: true, status: 200, body: { ok: false, err: "denied" } });
    return deckFetchJson("/api/demo", { staleKey: "demo" }).then(function() {
      out.envelope = { unexpected: true };
    }, function(err) {
      out.envelope = { kind: err.kind, msg: err.message, lastFetch: _LAST_FETCH.demo };
    });
  }).then(function() {
    // 5. Shape validation failure
    _LAST_FETCH.demo = 999;
    queueResponse({ ok: true, status: 200, body: { notArray: true } });
    return deckFetchJson("/api/demo", { staleKey: "demo", validate: Array.isArray }).then(function() {
      out.badShape = { unexpected: true };
    }, function(err) {
      out.badShape = { kind: err.kind, lastFetch: _LAST_FETCH.demo };
    });
  }).then(function() {
    // 6. Network error
    _LAST_FETCH.demo = 999;
    queueResponse({ networkError: "ECONNREFUSED" });
    return deckFetchJson("/api/demo", { staleKey: "demo" }).then(function() {
      out.netErr = { unexpected: true };
    }, function(err) {
      out.netErr = { kind: err.kind, lastFetch: _LAST_FETCH.demo };
    });
  }).then(function() {
    // 7. In-flight deduplication coalesces rapid calls and clears after settlement
    var resolveFirst;
    var pending = new Promise(function(res) { resolveFirst = res; });
    queueResponse({ promise: pending });
    var beforeCalls = fetchCalls.length;
    var p1 = deckFetchJson("/api/demo", { staleKey: "dedupeKey", dedupe: true, validate: Array.isArray });
    var p2 = deckFetchJson("/api/demo", { staleKey: "dedupeKey", dedupe: true, validate: Array.isArray });
    var samePromise = (p1 === p2);
    var callsDuringInflight = fetchCalls.length - beforeCalls;
    resolveFirst({ ok: true, status: 200, json: function() { return Promise.resolve([1, 2]); } });
    return Promise.all([p1, p2]).then(function(vals) {
      out.dedupe = {
        samePromise: samePromise,
        callsDuringInflight: callsDuringInflight,
        v1: vals[0],
        v2: vals[1],
        lastFetchPositive: _LAST_FETCH.dedupeKey > 0
      };
      // After settlement, a new call makes a fresh fetch
      queueResponse({ ok: true, status: 200, body: [3] });
      return deckFetchJson("/api/demo", { staleKey: "dedupeKey", dedupe: true, validate: Array.isArray });
    }).then(function(val3) {
      out.afterSettle = { val: val3, totalNewCalls: fetchCalls.length - beforeCalls };
      finish(out);
    });
  });
})();
"""
        res = _run_node_vm([self.src["helper"]], scenario)
        self.assertEqual(res["_unhandledRejections"], [])
        self.assertEqual(res["http401"], {"kind": "http", "status": 401, "lastFetch": 0})
        self.assertEqual(res["http500"], {"kind": "http", "status": 500, "lastFetch": 0})
        self.assertEqual(res["badJson"], {"kind": "parse", "lastFetch": 0})
        self.assertEqual(res["envelope"], {"kind": "envelope", "msg": "denied", "lastFetch": 0})
        self.assertEqual(res["badShape"], {"kind": "shape", "lastFetch": 0})
        self.assertEqual(res["netErr"], {"kind": "network", "lastFetch": 0})
        self.assertTrue(res["dedupe"]["samePromise"])
        self.assertEqual(res["dedupe"]["callsDuringInflight"], 1)
        self.assertEqual(res["dedupe"]["v1"], [1, 2])
        self.assertEqual(res["dedupe"]["v2"], [1, 2])
        self.assertTrue(res["dedupe"]["lastFetchPositive"])
        self.assertEqual(res["afterSettle"], {"val": [3], "totalNewCalls": 2})

    def test_wifi_fallbacks_preserve_array_and_avoid_drawfx2_crash(self):
        scenario = r"""
makeEl("wf");
(function() {
  var out = {};
  connect();
  var sock = wsInstances[0];

  // 1. WS frame omits wifi, /api/wifi returns HTTP 401 JSON error
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  sock.onmessage({ data: JSON.stringify({ state: { wifi: "SCANNING" } }) });

  flushMicrotasks().then(function() {
    var fxErr401 = null;
    try { drawFx2(); } catch (e) { fxErr401 = String(e); }
    out.connect401 = {
      isArray: Array.isArray(M.wifi),
      len: M.wifi.length,
      fxErr: fxErr401
    };

    // 2. WS frame omits wifi, /api/wifi returns HTTP 500 JSON error
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    sock.onmessage({ data: JSON.stringify({ state: { wifi: "SCANNING" } }) });
    return flushMicrotasks();
  }).then(function() {
    var fxErr500 = null;
    try { drawFx2(); } catch (e) { fxErr500 = String(e); }
    out.connect500 = {
      isArray: Array.isArray(M.wifi),
      fxErr: fxErr500
    };

    // 3. poll() /api/stage2 omits wifi, /api/wifi returns HTTP 401
    queueResponse({ ok: true, status: 200, body: { state: { wifi: "SCANNING" } } });
    queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
    poll();
    return flushMicrotasks();
  }).then(function() {
    var fxErrPoll = null;
    try { drawFx2(); } catch (e) { fxErrPoll = String(e); }
    out.poll401 = {
      isArray: Array.isArray(M.wifi),
      fxErr: fxErrPoll
    };

    // 4. Valid /api/wifi array populates M.wifi and subsequent 500 preserves it
    queueResponse({ ok: true, status: 200, body: { state: { wifi: "SCANNING" } } });
    queueResponse({ ok: true, status: 200, body: [{ bssid: "aa:bb:cc:dd:ee:01", mhz: 2437, rssi: -55, last: NOW / 1000 }] });
    poll();
    return flushMicrotasks();
  }).then(function() {
    out.afterValid = { isArray: Array.isArray(M.wifi), len: M.wifi.length };

    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    sock.onmessage({ data: JSON.stringify({ state: { wifi: "SCANNING" } }) });
    return flushMicrotasks();
  }).then(function() {
    out.after500Preserve = { isArray: Array.isArray(M.wifi), len: M.wifi.length };
    // Verify no saveCache call ever stored a non-array M.wifi
    var anyCorruptCache = false;
    for (var i = 0; i < saveCacheCalls.length; i++) {
      if (saveCacheCalls[i] && !Array.isArray(saveCacheCalls[i].wifi)) anyCorruptCache = true;
    }
    out.anyCorruptCache = anyCorruptCache;
    finish(out);
  });
})();
"""
        res = _run_node_vm(
            [self.src["helper"], "var HISTS={};", self.src["connect_poll_hist"], self.src["draw_fx2"]],
            scenario,
        )
        self.assertEqual(res["_unhandledRejections"], [])
        self.assertTrue(res["connect401"]["isArray"])
        self.assertIsNone(res["connect401"]["fxErr"])
        self.assertTrue(res["connect500"]["isArray"])
        self.assertIsNone(res["connect500"]["fxErr"])
        self.assertTrue(res["poll401"]["isArray"])
        self.assertIsNone(res["poll401"]["fxErr"])
        self.assertEqual(res["afterValid"], {"isArray": True, "len": 1})
        self.assertEqual(res["after500Preserve"], {"isArray": True, "len": 1})
        self.assertFalse(res["anyCorruptCache"])

    def test_heat_fp_lte_truth_preserve_state_and_avoid_zero_rf_fallbacks(self):
        scenario = r"""
makeEl("heatC");
makeEl("heatMeta");
makeEl("fpGrid");
makeEl("fpMeta");
makeEl("lteC");
makeEl("lteTruthMeta");
makeEl("lteTruthKv");

(function() {
  var out = {};

  // 1. Initial HTTP 401 on all three panels (empty prior state)
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawHeat();
  drawFP();
  drawLTETruth();

  flushMicrotasks().then(function() {
    out.empty401 = {
      heatMeta: $("heatMeta").textContent,
      heatLastFetch: _LAST_FETCH.heat,
      fpMeta: $("fpMeta").textContent,
      fpHtml: $("fpGrid").innerHTML,
      fpLastFetch: _LAST_FETCH.fp,
      lteMeta: $("lteTruthMeta").textContent,
      lteKv: $("lteTruthKv").innerHTML,
      lteLastFetch: _LAST_FETCH.lteTruth
    };

    // 2. refreshStaleEndpoints immediately retries wifi & lte panels and recovers on HTTP 200
    var beforeRetry = fetchCalls.length;
    queueResponse({ ok: true, status: 200, body: { chans: [6], grid: { "6": [3] }, t0: 1000, ts: 2200, bucket: 300 } });
    queueResponse({ ok: true, status: 200, body: [{ bssid: "aa:bb:cc:dd:ee:01", oui: "AA:BB:CC", ssid: "LAB_AP", chan: 6, rssi: -52, dwell_s: 600, hist_n: 5, sight_n: 2 }] });
    queueResponse({ ok: true, status: 200, body: { cells: [{ pci: 101, earfcn: 600, n: 10, active_buckets: 4, first: 1000, last: 2000 }], sim: "READY", bucket_count: 144, mib: { dl_bw: "10MHz", phich: "1/6" }, mib_ts: 2000 } });
    refreshStaleEndpoints("wifi");
    refreshStaleEndpoints("lte");
    out.retriedCount = fetchCalls.length - beforeRetry;
    return flushMicrotasks();
  }).then(function() {
    out.afterValid = {
      heatMeta: $("heatMeta").textContent,
      heatLastFetchPos: _LAST_FETCH.heat > 0,
      fpMeta: $("fpMeta").textContent,
      fpHtml: $("fpGrid").innerHTML,
      fpLastFetchPos: _LAST_FETCH.fp > 0,
      lteMeta: $("lteTruthMeta").textContent,
      lteKv: $("lteTruthKv").innerHTML,
      lteLastFetchPos: _LAST_FETCH.lteTruth > 0
    };

    // 3. Subsequent HTTP 500 preserves prior valid data/cards/kv and updates meta + resets _LAST_FETCH
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawHeat();
    drawFP();
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    out.after500Preserve = {
      heatDataPreserved: !!(_HEAT_DATA && Array.isArray(_HEAT_DATA.chans) && _HEAT_DATA.chans.length === 1),
      heatMeta: $("heatMeta").textContent,
      heatLastFetch: _LAST_FETCH.heat,
      fpHtml: $("fpGrid").innerHTML,
      fpMeta: $("fpMeta").textContent,
      fpLastFetch: _LAST_FETCH.fp,
      lteDataPreserved: !!(_LTE_TRUTH_DATA && Array.isArray(_LTE_TRUTH_DATA.cells) && _LTE_TRUTH_DATA.cells.length === 1),
      lteKv: $("lteTruthKv").innerHTML,
      lteMeta: $("lteTruthMeta").textContent,
      lteLastFetch: _LAST_FETCH.lteTruth
    };
    finish(out);
  });
})();
"""
        res = _run_node_vm(
            [
                self.src["esc"],
                self.src["fmtdwell"],
                self.src["helper"],
                "function fetchHist(){}",
                self.src["refresh"],
                self.src["heat"],
                self.src["fp"],
                self.src["lte_acks"],
            ],
            scenario,
        )
        self.assertEqual(res["_unhandledRejections"], [])

        e = res["empty401"]
        self.assertIn("HTTP 401", e["heatMeta"])
        self.assertNotIn("NO CHANNEL DATA", e["heatMeta"])
        self.assertEqual(e["heatLastFetch"], 0)
        self.assertIn("HTTP 401", e["fpMeta"])
        self.assertIn("HTTP 401", e["fpHtml"])
        self.assertEqual(e["fpLastFetch"], 0)
        self.assertIn("HTTP 401", e["lteMeta"])
        self.assertNotIn("NO CELL DATA 24H", e["lteMeta"])
        self.assertNotIn("SIM: ABSENT", e["lteKv"])
        self.assertEqual(e["lteLastFetch"], 0)

        self.assertEqual(res["retriedCount"], 3)
        v = res["afterValid"]
        self.assertIn("PEAK", v["heatMeta"])
        self.assertTrue(v["heatLastFetchPos"])
        self.assertIn("LAB_AP", v["fpHtml"])
        self.assertTrue(v["fpLastFetchPos"])
        self.assertIn("1 CARRIER", v["lteMeta"])
        self.assertIn("SIM: <b>READY</b>", v["lteKv"])
        self.assertTrue(v["lteLastFetchPos"])

        p = res["after500Preserve"]
        self.assertTrue(p["heatDataPreserved"])
        self.assertIn("HTTP 500", p["heatMeta"])
        self.assertEqual(p["heatLastFetch"], 0)
        self.assertIn("LAB_AP", p["fpHtml"])
        self.assertIn("HTTP 500", p["fpMeta"])
        self.assertEqual(p["fpLastFetch"], 0)
        self.assertTrue(p["lteDataPreserved"])
        self.assertIn("SIM: <b>READY</b>", p["lteKv"])
        self.assertIn("HTTP 500", p["lteMeta"])
        self.assertEqual(p["lteLastFetch"], 0)

    def test_acks_preserve_state_and_post_ack_toasts_errors(self):
        scenario = r"""
(function() {
  var out = {};
  window.ACKS = { "alr_1": "ACK" };
  M = { state: {} };

  // 1. /api/acks HTTP 401, HTTP 500, and HTTP 200 error envelope preserve window.ACKS
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  fetchACKS();
  flushMicrotasks().then(function() {
    out.acks401 = Object.assign({}, window.ACKS);
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    fetchACKS();
    return flushMicrotasks();
  }).then(function() {
    out.acks500 = Object.assign({}, window.ACKS);
    queueResponse({ ok: true, status: 200, body: { ok: false, err: "unauthorized" } });
    fetchACKS();
    return flushMicrotasks();
  }).then(function() {
    out.acksEnv = Object.assign({}, window.ACKS);
    queueResponse({ ok: true, status: 200, body: ["not", "an", "object"] });
    fetchACKS();
    return flushMicrotasks();
  }).then(function() {
    out.acksArr = Object.assign({}, window.ACKS);

    // 2. postAck HTTP 400, 413, 500, and network error preserve window.ACKS and call toast()
    queueResponse({ ok: false, status: 400, body: { ok: false, err: "invalid_state" } });
    postAck("alr_2", "BAD");
    return flushMicrotasks();
  }).then(function() {
    out.post400 = { acks: Object.assign({}, window.ACKS), toast: toasts[toasts.length - 1] };
    queueResponse({ ok: false, status: 413, body: { ok: false, err: "payload_too_large" } });
    postAck("alr_2", "ACK");
    return flushMicrotasks();
  }).then(function() {
    out.post413 = { acks: Object.assign({}, window.ACKS), toast: toasts[toasts.length - 1] };
    queueResponse({ ok: false, status: 500, body: { ok: false, err: "ack_write_failed" } });
    postAck("alr_2", "ACK");
    return flushMicrotasks();
  }).then(function() {
    out.post500 = { acks: Object.assign({}, window.ACKS), toast: toasts[toasts.length - 1] };
    queueResponse({ networkError: "offline" });
    postAck("alr_2", "ACK");
    return flushMicrotasks();
  }).then(function() {
    out.postNet = { acks: Object.assign({}, window.ACKS), toast: toasts[toasts.length - 1] };

    // 3. Valid postAck 200 updates window.ACKS
    queueResponse({ ok: true, status: 200, body: { ok: true, acks: { "alr_1": "ACK", "alr_2": "SNOOZE" } } });
    postAck("alr_2", "SNOOZE");
    return flushMicrotasks();
  }).then(function() {
    out.postOk = Object.assign({}, window.ACKS);
    finish(out);
  });
})();
"""
        res = _run_node_vm([self.src["esc"], self.src["helper"], self.src["lte_acks"]], scenario)
        self.assertEqual(res["_unhandledRejections"], [])
        self.assertEqual(res["acks401"], {"alr_1": "ACK"})
        self.assertEqual(res["acks500"], {"alr_1": "ACK"})
        self.assertEqual(res["acksEnv"], {"alr_1": "ACK"})
        self.assertEqual(res["acksArr"], {"alr_1": "ACK"})

        self.assertEqual(res["post400"]["acks"], {"alr_1": "ACK"})
        self.assertIn("HTTP 400", res["post400"]["toast"])
        self.assertEqual(res["post413"]["acks"], {"alr_1": "ACK"})
        self.assertIn("HTTP 413", res["post413"]["toast"])
        self.assertEqual(res["post500"]["acks"], {"alr_1": "ACK"})
        self.assertIn("HTTP 500", res["post500"]["toast"])
        self.assertEqual(res["postNet"]["acks"], {"alr_1": "ACK"})
        self.assertIn("network error", res["postNet"]["toast"])

        self.assertEqual(res["postOk"], {"alr_1": "ACK", "alr_2": "SNOOZE"})

    def test_hud_fetchers_staleness_reset_fm_partial_fail_and_race_protection(self):
        scenario = r"""
makeEl("narr");
makeEl("ebBatt");
makeEl("ebUsb");
makeEl("ebDaemon");
makeEl("ebDb");
makeEl("ebAlr");
makeEl("ebUp");
makeEl("ebMac");

(function() {
  var out = {};
  M = { state: {} };
  VIEW = "hud";

  // 1. All four HUD fetchers fail -> all _LAST_FETCH entries reset to 0
  setFetchHandler(function(url) {
    if (url === "/api/estate") return Promise.resolve({ ok: false, status: 401, json: function() { return Promise.resolve({ ok: false, err: "unauthorized" }); } });
    if (url === "/api/insights") return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.resolve({ error: "internal server error" }); } });
    if (url === "/api/hist") return Promise.reject(new Error("offline"));
    if (url === "/api/meta") return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ watch: ["w:1"], occ: { wifi: 1 }, presence_1h: 2 }); } });
    if (url.indexOf("/api/hists") === 0) return Promise.resolve({ ok: false, status: 500, json: function() { return Promise.resolve({ error: "hists down" }); } });
    return Promise.reject(new Error("unexpected " + url));
  });

  fetchEST();
  fetchINS();
  fm();
  fetchHist();

  flushMicrotasks().then(function() {
    out.afterFail = {
      est: _LAST_FETCH.est,
      ins: _LAST_FETCH.ins,
      fm: _LAST_FETCH.fm,
      hist: _LAST_FETCH.hist,
      watchUpdated: !!WATCH["w:1"]
    };

    // 2. refreshStaleEndpoints("hud") immediately retries all 4 endpoints
    var retryUrls = [];
    setFetchHandler(function(url) {
      retryUrls.push(url);
      if (url === "/api/estate") return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ battery_pct: 80, usb_online: "1", daemons_up: 5, daemons_total: 5, rfdb_bytes: 2097152, alerts_n: 0, uptime_s: 3600, ts: 1000 }); } });
      if (url === "/api/insights") return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ contacts: {}, arrivals: [], approaching: [], receding: [] }); } });
      if (url === "/api/hist") return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ phy: [[1, -60]], cellcounts: [], events: [] }); } });
      if (url === "/api/meta") return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 1 }); } });
      if (url.indexOf("/api/hists") === 0) return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ "w:1": [[10, -55]] }); } });
      return Promise.reject(new Error("unexpected " + url));
    });
    refreshStaleEndpoints("hud");
    return flushMicrotasks().then(function() {
      out.retryUrls = retryUrls.sort();
      out.afterRecovery = {
        estPos: _LAST_FETCH.est > 0,
        insPos: _LAST_FETCH.ins > 0,
        fmPos: _LAST_FETCH.fm > 0,
        histPos: _LAST_FETCH.hist > 0
      };
    });
  }).then(function() {
    // 3. fm() HISTS_REQ_ID race protection: slow older hists must not clobber newer hists or _LAST_FETCH.fm
    var resolveOldHists;
    var callIdx = 0;
    setFetchHandler(function(url) {
      if (url === "/api/meta") {
        return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 3 }); } });
      }
      if (url.indexOf("/api/hists") === 0) {
        callIdx++;
        if (callIdx === 1) {
          return new Promise(function(res) { resolveOldHists = res; });
        }
        return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ "w:new": [[20, -50]] }); } });
      }
      return Promise.reject(new Error("unexpected " + url));
    });
    fm("hud");
    fm("fx");
    return flushMicrotasks().then(function() {
      // Now settle the stale first /api/hists with an error
      resolveOldHists({ ok: false, status: 500, json: function() { return Promise.resolve({ error: "stale fail" }); } });
      return flushMicrotasks();
    }).then(function() {
      out.race = {
        histsKeys: Object.keys(HISTS),
        histsMins: HISTS_MINS,
        fmLastFetchPos: _LAST_FETCH.fm > 0
      };
      finish(out);
    });
  });
})();
"""
        res = _run_node_vm(
            [
                self.src["esc"],
                self.src["helper"],
                self.src["refresh"],
                self.src["connect_poll_hist"],
                self.src["ins_fm_est"],
            ],
            scenario,
        )
        self.assertEqual(res["_unhandledRejections"], [])
        self.assertEqual(res["afterFail"], {"est": 0, "ins": 0, "fm": 0, "hist": 0, "watchUpdated": True})
        self.assertEqual(
            res["retryUrls"],
            ["/api/estate", "/api/hist", "/api/hists", "/api/insights", "/api/meta"],
        )
        self.assertEqual(
            res["afterRecovery"],
            {"estPos": True, "insPos": True, "fmPos": True, "histPos": True},
        )
        self.assertEqual(res["race"], {"histsKeys": ["w:new"], "histsMins": 1440, "fmLastFetchPos": True})

    def test_pres_error_state_and_recovery(self):
        scenario = r"""
makeEl("narr");
makeEl("presNow");
makeEl("presGrid");
makeEl("presCount");
makeEl("presLedger");
makeEl("presLedgerMeta");

(function() {
  var out = {};
  VIEW = "pres";
  INS = null;

  // 1. fetchINS() fails with HTTP 401 while INS === null
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  fetchINS();

  flushMicrotasks().then(function() {
    out.after401 = {
      presNow: $("presNow").innerHTML,
      presGrid: $("presGrid").innerHTML,
      presCount: $("presCount").textContent,
      presLedger: $("presLedger").innerHTML,
      presLedgerMeta: $("presLedgerMeta").textContent,
      insLastFetch: _LAST_FETCH.ins,
      ledgerLastFetch: _LAST_FETCH.presLedger
    };

    // 2. refreshStaleEndpoints("pres") retries fetchINS() and recovers on HTTP 200
    queueResponse({
      ok: true,
      status: 200,
      body: {
        contacts: {
          "w:aa:bb:cc:dd:ee:01": {
            label: "OP_PHONE",
            last_ago: 10,
            close: -52,
            dwell_h: 1.5,
            slope: 0.2,
            n: 12,
            labeled: true,
            hours: [0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,1,3]
          }
        },
        arrivals: [],
        approaching: [],
        receding: []
      }
    });
    refreshStaleEndpoints("pres");
    return flushMicrotasks();
  }).then(function() {
    out.after200 = {
      presNow: $("presNow").innerHTML,
      presCount: $("presCount").textContent,
      presLedger: $("presLedger").innerHTML,
      presLedgerMeta: $("presLedgerMeta").textContent,
      insLastFetchPos: _LAST_FETCH.ins > 0,
      insErr: INS_ERR
    };
    finish(out);
  });
})();
"""
        res = _run_node_vm(
            [
                self.src["esc"],
                self.src["fmtdur"],
                self.src["helper"],
                self.src["refresh"],
                self.src["ins_fm_est"],
                self.src["pres_ledger"],
                self.src["load_pres"],
            ],
            scenario,
        )
        self.assertEqual(res["_unhandledRejections"], [])

        e = res["after401"]
        self.assertIn("PRESENCE ERROR (HTTP 401)", e["presNow"])
        self.assertNotIn("NOBODY IN RANGE RIGHT NOW", e["presNow"])
        self.assertIn("PRESENCE ERROR (HTTP 401)", e["presGrid"])
        self.assertIn("PRESENCE ERROR (HTTP 401)", e["presCount"])
        self.assertIn("PRESENCE ERROR (HTTP 401)", e["presLedger"])
        self.assertNotIn("TRACKED", e["presLedger"])
        self.assertIn("PRESENCE ERROR (HTTP 401)", e["presLedgerMeta"])
        self.assertEqual(e["insLastFetch"], 0)
        self.assertEqual(e["ledgerLastFetch"], 0)

        r = res["after200"]
        self.assertIn("OP_PHONE", r["presNow"])
        self.assertIn("1 here now", r["presCount"])
        self.assertIn("TRACKED <b>1</b>", r["presLedger"])
        self.assertIn("1 tracked", r["presLedgerMeta"])
        self.assertTrue(r["insLastFetchPos"])
        self.assertIsNone(r["insErr"])


if __name__ == "__main__":
    unittest.main()
