import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as f:
        return f.read()


def _extract_js_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found in deck/index.html: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found in deck/index.html: {end_marker!r}")
    return html[start:end]


def _extract_tm_and_timeline_snippets():
    html = _read_index_html()
    tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
    spark_block = _extract_js_block(html, "function spark(){", "function timeline(cons,alerts){")
    timeline_block = _extract_js_block(html, "function timeline(cons,alerts){", "function renderWifi()")
    fm_block = _extract_js_block(html, "function fm(){", "setTimeout(function(){if(!document.hidden")
    return tm_block, spark_block, timeline_block, fm_block


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node, "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


def _build_harness_prefix():
    tm_block, spark_block, timeline_block, fm_block = _extract_tm_and_timeline_snippets()
    return f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var VIEW = "hud";
var M = {{ state: {{}}, watchdog: {{ alerts: [] }} }};
var HIST = null;
var HISTS = {{}};
var hist = [];
var WATCH = {{}}, OCC = {{}}, PRES = 0, DRAWK = null;
var _LAST_FETCH = {{}};
var seen = {{}};
var renderCalls = 0;
function render() {{ renderCalls++; }}
function drawFx2() {{}}
function drawSigLab() {{}}
function openDrawer() {{}}
function fieldLoop() {{}}

var canvasOps = [];
var mockCtx = {{
  fillStyle: "",
  strokeStyle: "",
  lineWidth: 1,
  font: "",
  _path: [],
  fillRect: function(x, y, w, h) {{
    canvasOps.push({{ op: "fillRect", fillStyle: this.fillStyle, x: x, y: y, w: w, h: h }});
  }},
  fillText: function(txt, x, y) {{
    canvasOps.push({{ op: "fillText", fillStyle: this.fillStyle, txt: txt, x: x, y: y }});
  }},
  measureText: function(txt) {{
    return {{ width: String(txt).length * 5.5 }};
  }},
  beginPath: function() {{ this._path = []; }},
  moveTo: function(x, y) {{ this._path.push(["M", x, y]); }},
  lineTo: function(x, y) {{ this._path.push(["L", x, y]); }},
  stroke: function() {{
    canvasOps.push({{
      op: "stroke",
      strokeStyle: this.strokeStyle,
      lineWidth: this.lineWidth,
      path: this._path.slice()
    }});
  }}
}};

var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{
      id: id,
      width: id === "spk" ? 524 : 1818,
      height: id === "spk" ? 132 : 58,
      style: {{}},
      textContent: "",
      value: 0,
      attrs: {{}},
      setAttribute: function(k, v) {{ this.attrs[k] = v; }},
      getContext: function() {{ return mockCtx; }}
    }};
  }}
  return domNodes[id];
}}

var fetchLog = [];
var pendingFetches = [];
function fetch(url) {{
  fetchLog.push(url);
  var entry = {{ url: url, resolve: null, reject: null }};
  var p = new Promise(function(res, rej) {{
    entry.resolve = res;
    entry.reject = rej;
  }});
  pendingFetches.push(entry);
  return p;
}}

function flushMicrotasks() {{
  return new Promise(function(resolve) {{
    setImmediate(function() {{
      setImmediate(resolve);
    }});
  }});
}}

function makeHist(minsBack) {{
  var nowS = Math.floor(FIXED_NOW_MS / 1000);
  var out = {{ "w:aa:bb:cc:01": [], "w:aa:bb:cc:02": [], "l:310-410-101": [] }};
  for (var m = minsBack; m >= 0; m -= 2) {{
    var ts = nowS - m * 60;
    out["w:aa:bb:cc:01"].push([ts, -55 - (m % 10)]);
    out["w:aa:bb:cc:02"].push([ts, -68 - (m % 7)]);
    out["l:310-410-101"].push([ts, -85 - (m % 5)]);
  }}
  return out;
}}

var sampleContacts = [
  {{ key: "W:aa:bb:cc:01", skey: "w:aa:bb:cc:01", type: "WIFI BSS", sig: -55, first: Math.floor(FIXED_NOW_MS / 1000) - 7200 }},
  {{ key: "W:aa:bb:cc:02", skey: "w:aa:bb:cc:02", type: "WIFI BSS", sig: -68, first: Math.floor(FIXED_NOW_MS / 1000) - 7200 }},
  {{ key: "L:310-410-101", skey: "l:310-410-101", type: "LTE CELL", sig: -85, first: Math.floor(FIXED_NOW_MS / 1000) - 7200 }}
];
for (var si = 0; si < sampleContacts.length; si++) {{
  seen[sampleContacts[si].key] = sampleContacts[si].first;
}}

{tm_block}
{spark_block}
{timeline_block}
{fm_block}
"""


class TestTimeMachineProjection(unittest.TestCase):
    def test_es5_syntax_chrome56(self):
        html = _read_index_html()
        tm_block, spark_block, timeline_block, _ = _extract_tm_and_timeline_snippets()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        hud_block = _extract_js_block(html, "function updateCbRow(", "function shortSt(")
        occ_block = _extract_js_block(html, "var _hudOccSlots=null;", "var cbEl=$(\"cb\");")
        drawer_block = _extract_js_block(html, "function openDrawer(", "function closeDrawer(){")
        tabs_block = _extract_js_block(html, "function renderWifi(){", "function renderFx(){")
        combined = "\n".join([ago_block, tm_block, hud_block, spark_block, timeline_block, occ_block, drawer_block, tabs_block])
        forbidden_patterns = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"Number\.isFinite", "ES6 Number.isFinite"),
        ]
        for pat, desc in forbidden_patterns:
            self.assertIsNone(
                re.search(pat, combined),
                f"Found non-ES5 syntax ({desc}) in Time Machine / HUD / timeline code",
            )
        # Ensure it parses cleanly as JS
        res = _run_node(
            "new Function(" + json.dumps(combined) + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

    def test_replay_retains_contacts_beyond_45m_across_fm_polls(self):
        script = _build_harness_prefix() + """
(function() {
  HISTS = makeHist(40);
  tmSet(120);
  var req = pendingFetches.shift();
  req.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
  flushMicrotasks().then(function() {
    var beforeFm120 = tmCons(sampleContacts).length;
    // Simulate two 30s live fm() polls returning 40-minute /api/hists data
    fm();
    while (pendingFetches.length) {
      var p = pendingFetches.shift();
      if (p.url === "/api/hists") {
        p.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(40)); } });
      } else {
        p.resolve({ ok: true, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 3 }); } });
      }
    }
    return flushMicrotasks().then(function() {
      fm();
      while (pendingFetches.length) {
        var p2 = pendingFetches.shift();
        if (p2.url === "/api/hists") {
          p2.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(40)); } });
        } else {
          p2.resolve({ ok: true, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 3 }); } });
        }
      }
      return flushMicrotasks().then(function() {
        var afterFm120 = tmCons(sampleContacts).length;
        tmSet(360);
        var afterFm360 = tmCons(sampleContacts).length;
        tmSet(720);
        var afterFm720 = tmCons(sampleContacts).length;
        console.log(JSON.stringify({
          deep: TM.deep,
          loading: TM.loading,
          beforeFm120: beforeFm120,
          afterFm120: afterFm120,
          afterFm360: afterFm360,
          afterFm720: afterFm720,
          liveHistsLen: HISTS["w:aa:bb:cc:01"].length,
          tmHistsLen: TM_HISTS["w:aa:bb:cc:01"].length,
          deepFetchCount: fetchLog.filter(function(u) { return u === "/api/hists?mins=1440"; }).length
        }));
      });
    });
  });
})();
"""
        res = _run_node(script)
        self.assertTrue(res["deep"])
        self.assertFalse(res["loading"])
        self.assertEqual(res["beforeFm120"], 3)
        self.assertEqual(res["afterFm120"], 3)
        self.assertEqual(res["afterFm360"], 3)
        self.assertEqual(res["afterFm720"], 3)
        self.assertEqual(res["liveHistsLen"], 21)
        self.assertEqual(res["tmHistsLen"], 721)
        self.assertEqual(res["deepFetchCount"], 1)

    def test_retry_after_fetch_error_and_err_payload(self):
        script = _build_harness_prefix() + """
(function() {
  HISTS = makeHist(40);
  // 1. Network error rejection
  tmSet(180);
  var req1 = pendingFetches.shift();
  req1.reject(new Error("network down"));
  flushMicrotasks().then(function() {
    var afterReject = { deep: TM.deep, loading: TM.loading, hasCache: !!TM_HISTS };
    // 2. Server returns {err: ...}
    tmSet(180);
    var req2 = pendingFetches.shift();
    req2.resolve({ ok: true, json: function() { return Promise.resolve({ err: "db busy" }); } });
    return flushMicrotasks().then(function() {
      var afterErrObj = { deep: TM.deep, loading: TM.loading, hasCache: !!TM_HISTS };
      // 3. Recovery on next scrub
      tmSet(180);
      var req3 = pendingFetches.shift();
      req3.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
      return flushMicrotasks().then(function() {
        console.log(JSON.stringify({
          afterReject: afterReject,
          afterErrObj: afterErrObj,
          afterRecover: {
            deep: TM.deep,
            loading: TM.loading,
            hasCache: !!TM_HISTS,
            contacts: tmCons(sampleContacts).length
          },
          deepFetchCount: fetchLog.filter(function(u) { return u === "/api/hists?mins=1440"; }).length
        }));
      });
    });
  });
})();
"""
        res = _run_node(script)
        self.assertEqual(res["afterReject"], {"deep": False, "loading": False, "hasCache": False})
        self.assertEqual(res["afterErrObj"], {"deep": False, "loading": False, "hasCache": False})
        self.assertEqual(
            res["afterRecover"],
            {"deep": True, "loading": False, "hasCache": True, "contacts": 3},
        )
        self.assertEqual(res["deepFetchCount"], 3)

    def test_single_inflight_fetch_on_rapid_scrubs_and_fallback_to_hists(self):
        script = _build_harness_prefix() + """
(function() {
  HISTS = makeHist(40);
  tmSet(20);
  var fallbackContacts20 = tmCons(sampleContacts).length;
  tmSet(60);
  tmSet(120);
  tmSet(180);
  tmSet(240);
  var inflightCount = fetchLog.filter(function(u) { return u === "/api/hists?mins=1440"; }).length;
  var loadingWhileInflight = TM.loading;
  var deepWhileInflight = TM.deep;
  var req = pendingFetches.shift();
  req.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
  flushMicrotasks().then(function() {
    console.log(JSON.stringify({
      fallbackContacts20: fallbackContacts20,
      inflightCount: inflightCount,
      loadingWhileInflight: loadingWhileInflight,
      deepWhileInflight: deepWhileInflight,
      deepAfter: TM.deep,
      loadingAfter: TM.loading,
      contacts240: tmCons(sampleContacts).length
    }));
  });
})();
"""
        res = _run_node(script)
        self.assertEqual(res["fallbackContacts20"], 3)
        self.assertEqual(res["inflightCount"], 1)
        self.assertTrue(res["loadingWhileInflight"])
        self.assertFalse(res["deepWhileInflight"])
        self.assertTrue(res["deepAfter"])
        self.assertFalse(res["loadingAfter"])
        self.assertEqual(res["contacts240"], 3)

    def test_cache_reset_on_tmLive_tmSet_zero_and_late_response_ignored(self):
        script = _build_harness_prefix() + """
(function() {
  HISTS = makeHist(40);
  // Enter replay and resolve
  tmSet(120);
  var req1 = pendingFetches.shift();
  req1.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
  flushMicrotasks().then(function() {
    tmLive();
    var afterLive = { on: TM.on, deep: TM.deep, loading: TM.loading, cache: TM_HISTS };
    // Re-enter replay, then immediately click LIVE before fetch resolves
    tmSet(180);
    var req2 = pendingFetches.shift();
    tmLive();
    req2.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
    return flushMicrotasks().then(function() {
      var afterLateResolve = { on: TM.on, deep: TM.deep, loading: TM.loading, cache: TM_HISTS };
      // Enter replay, resolve, then exit via tmSet(0)
      tmSet(240);
      var req3 = pendingFetches.shift();
      req3.resolve({ ok: true, json: function() { return Promise.resolve(makeHist(1440)); } });
      return flushMicrotasks().then(function() {
        var beforeZero = { on: TM.on, deep: TM.deep, hasCache: !!TM_HISTS };
        tmSet(0);
        var afterZero = { on: TM.on, deep: TM.deep, loading: TM.loading, cache: TM_HISTS };
        console.log(JSON.stringify({
          afterLive: afterLive,
          afterLateResolve: afterLateResolve,
          beforeZero: beforeZero,
          afterZero: afterZero,
          deepFetchCount: fetchLog.filter(function(u) { return u === "/api/hists?mins=1440"; }).length
        }));
      });
    });
  });
})();
"""
        res = _run_node(script)
        self.assertEqual(res["afterLive"], {"on": False, "deep": False, "loading": False, "cache": None})
        self.assertEqual(res["afterLateResolve"], {"on": False, "deep": False, "loading": False, "cache": None})
        self.assertEqual(res["beforeZero"], {"on": True, "deep": True, "hasCache": True})
        self.assertEqual(res["afterZero"], {"on": False, "deep": False, "loading": False, "cache": None})
        self.assertEqual(res["deepFetchCount"], 3)

    def test_timeline_draws_replay_cursor_and_live_marker(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  var nowS = NOW / 1000;
  var tw = nowS - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  // 1. Live mode: only white marker, no cyan cursor stroke
  TM.on = false;
  canvasOps = [];
  timeline(sampleContacts, []);
  var liveWhite = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#ffffff"; });
  var liveCyan = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; });

  // 2. Replay at -360m (6 hours ago)
  tmSet(360);
  canvasOps = [];
  timeline(sampleContacts, []);
  var replayWhite = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#ffffff"; });
  var replayCyan = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; });
  var replayLabel = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#2dccd3"; });

  // 3. Replay near right edge (-5m)
  tmSet(5);
  canvasOps = [];
  timeline(sampleContacts, []);
  var edgeRightLabel = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#2dccd3"; });

  // 4. Replay at left edge (-1440m)
  tmSet(1440);
  canvasOps = [];
  timeline(sampleContacts, []);
  var edgeLeftLabel = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#2dccd3"; });

  console.log(JSON.stringify({
    expectedNowX: expectedPx(nowS) + 0.5,
    expected360X: expectedPx(nowS - 360 * 60) + 0.5,
    liveWhiteCount: liveWhite.length,
    liveCyanCount: liveCyan.length,
    replayWhiteX: replayWhite[0].path[0][1],
    replayCyanX: replayCyan[0].path[0][1],
    replayCyanLineWidth: replayCyan[0].lineWidth,
    replayLabel: replayLabel[0],
    edgeRightLabel: edgeRightLabel[0],
    edgeLeftLabel: edgeLeftLabel[0],
    finalLineWidth: mockCtx.lineWidth
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["liveWhiteCount"], 1)
        self.assertEqual(res["liveCyanCount"], 0)
        self.assertAlmostEqual(res["replayWhiteX"], res["expectedNowX"], places=2)
        self.assertAlmostEqual(res["replayCyanX"], res["expected360X"], places=2)
        self.assertEqual(res["replayCyanLineWidth"], 2)
        self.assertEqual(res["replayLabel"]["txt"], "-360m")
        self.assertGreaterEqual(res["edgeLeftLabel"]["x"], 60)
        self.assertLessEqual(res["edgeRightLabel"]["x"], 1818 - 28)
        self.assertEqual(res["finalLineWidth"], 1)

    def test_spark_diag_kb_zero_baseline_and_byte_scale_labels(self):
        script = _build_harness_prefix() + """
(function() {
  var nowS = Math.floor(FIXED_NOW_MS / 1000);
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  HIST = null;

  // 1. All zero DIAG kB values: must sit flat on yBot (118), never lifted by 8px floor, with maxB=1k
  hist = [[nowS - 60, 0, 1], [nowS - 30, 0, 1], [nowS, 0, 1]];
  canvasOps = [];
  spark();
  var zeroStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];
  var zeroScale = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#ff4d9e" && o.x < 40; });

  // 2. Single zero DIAG kB point: flat on yBot (118)
  hist = [[nowS, 0, 1]];
  canvasOps = [];
  spark();
  var singleZeroStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];

  // 3. Linear scaling 0..500 kB: 0 -> yBot(118), 250 -> yMid(73), 500 -> yTop(28)
  hist = [[nowS - 60, 0, 1], [nowS - 30, 250, 1], [nowS, 500, 1]];
  canvasOps = [];
  spark();
  var linStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];
  var linScale = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#ff4d9e" && o.x < 40; });

  // 4. Megabyte formatting (2048 kB -> 2.0M)
  hist = [[nowS - 60, 0, 1], [nowS, 2048, 1]];
  canvasOps = [];
  spark();
  var mbScale = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#ff4d9e" && o.x < 40; });

  console.log(JSON.stringify({
    zeroYs: zeroStroke.path.map(function(p) { return p[2]; }),
    zeroScaleTexts: zeroScale.map(function(t) { return t.txt; }),
    singleZeroYs: singleZeroStroke.path.map(function(p) { return p[2]; }),
    linYs: linStroke.path.map(function(p) { return p[2]; }),
    linScaleTexts: linScale.map(function(t) { return t.txt; }),
    mbScaleTexts: mbScale.map(function(t) { return t.txt; })
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["zeroYs"], [118, 118, 118])
        self.assertEqual(res["zeroScaleTexts"], ["1k", "0"])
        self.assertEqual(res["singleZeroYs"], [118, 118])
        self.assertEqual(res["linYs"], [118, 73, 28])
        self.assertEqual(res["linScaleTexts"], ["500k", "0"])
        self.assertEqual(res["mbScaleTexts"], ["2.0M", "0"])

    def test_spark_timestamp_alignment_and_fallbacks(self):
        script = _build_harness_prefix() + """
(function() {
  var nowS = Math.floor(FIXED_NOW_MS / 1000);
  var xLeft = 40, xRight = 524 - 42, pW = xRight - xLeft;

  // 1. Shared [tMin, tMax] across 1h HIST.phy and 10m hist (M.phy.vals empty)
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  HIST = {
    phy: [
      [nowS - 3600, -100],
      [nowS - 1800, -80],
      [nowS, -60]
    ]
  };
  hist = [
    [nowS - 600, 100, 2],
    [nowS, 200, 2]
  ];
  canvasOps = [];
  spark();
  var diagStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];
  var phyStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; })[0];

  // 2. Fallback when HIST.phy is empty/unloaded and M.phy.vals has live samples
  HIST = { phy: [] };
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [-70, -65, -60, -55] } };
  hist = [[nowS - 10, 50, 1], [nowS, 100, 1]];
  canvasOps = [];
  spark();
  var fallbackDiag = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];
  var fallbackPhy = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; })[0];

  // 3. Identical timestamps (tMin === tMax) must not produce NaN
  HIST = null;
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  hist = [[nowS, 0, 1], [nowS, 10, 1]];
  canvasOps = [];
  spark();
  var sameTsDiag = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; })[0];

  console.log(JSON.stringify({
    expectedDiagStartX: xLeft + (3000 / 3600) * pW,
    expectedDiagEndX: xRight,
    expectedPhyXs: [xLeft, xLeft + 0.5 * pW, xRight],
    diagXs: diagStroke.path.map(function(p) { return p[1]; }),
    phyXs: phyStroke.path.map(function(p) { return p[1]; }),
    fallbackDiagXs: fallbackDiag.path.map(function(p) { return p[1]; }),
    fallbackPhyCount: fallbackPhy.path.length,
    sameTsHasNaN: sameTsDiag.path.some(function(p) { return isNaN(p[1]) || isNaN(p[2]); })
  }));
})();
"""
        res = _run_node(script)
        self.assertAlmostEqual(res["diagXs"][0], res["expectedDiagStartX"], places=2)
        self.assertAlmostEqual(res["diagXs"][1], res["expectedDiagEndX"], places=2)
        self.assertEqual(len(res["phyXs"]), 3)
        for got, exp in zip(res["phyXs"], res["expectedPhyXs"]):
            self.assertAlmostEqual(got, exp, places=2)
        self.assertAlmostEqual(res["fallbackDiagXs"][0], 40.0, places=2)
        self.assertAlmostEqual(res["fallbackDiagXs"][1], 482.0, places=2)
        self.assertEqual(res["fallbackPhyCount"], 4)
        self.assertFalse(res["sameTsHasNaN"])

    def test_render_guards_hist_push_during_tm_replay(self):
        html = _read_index_html()
        render_block = _extract_js_block(html, "function render(){", "function shortSt(")
        self.assertIn("if(!TM.on){hist.push(", render_block)

    def test_timeline_filters_contacts_older_than_24h_and_invalid(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  var nowS = NOW / 1000;
  var tw = nowS - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  var contacts = [
    { key: "W:old:1", first: nowS - 90000 },
    { key: "W:old:2", first: nowS - 172800 },
    { key: "W:null", first: null },
    { key: "W:nan", first: NaN },
    { key: "W:missing" },
    { key: "W:in:6h", first: nowS - 21600 },
    { key: "W:in:1h", first: nowS - 3600 }
  ];
  seen = {
    "W:old:1": nowS - 90000,
    "W:old:2": nowS - 172800,
    "W:null": null,
    "W:nan": NaN,
    "W:in:6h": nowS - 21600,
    "W:in:1h": nowS - 3600
  };
  TM.on = false;
  canvasOps = [];
  timeline(contacts, []);

  // Contact bars are cyan (#2dccd3) rects at y=25, w=3, h=14
  var contactRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#2dccd3" && o.y === 25 && o.w === 3 && o.h === 14;
  });
  var clampedAt56 = contactRects.filter(function(o) { return Math.abs(o.x - 55) < 0.01; });

  console.log(JSON.stringify({
    count: contactRects.length,
    xs: contactRects.map(function(o) { return o.x; }),
    expectedXs: [expectedPx(nowS - 21600) - 1, expectedPx(nowS - 3600) - 1],
    clampedAt56Count: clampedAt56.length
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["clampedAt56Count"], 0)
        for got, exp in zip(res["xs"], res["expectedXs"]):
            self.assertAlmostEqual(got, exp, places=2)

    def test_timeline_plots_resident_wifi_last_and_updated_lte_recency(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  var nowS = NOW / 1000;
  var tw = nowS - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  // Resident Wi-Fi APs first discovered >24h ago but observed recently,
  // plus an LTE cell whose initial sighting in seen[] is -5H while latest poll c.t is -10m,
  // plus fallback contacts without last (falling back to first, then seen[key]).
  var contacts = [
    { key: "W:aa:bb:cc:dd:ee:01", first: nowS - 200000, last: nowS - 180 },
    { key: "W:aa:bb:cc:dd:ee:02", first: nowS - 172800, last: nowS - 1200 },
    { key: "L:123:66786", first: nowS - 600, last: nowS - 600 },
    { key: "W:legacy:first", first: nowS - 7200 },
    { key: "W:legacy:seen" },
    { key: "W:stale:both", first: nowS - 200000, last: nowS - 90000 }
  ];
  seen = {
    "W:aa:bb:cc:dd:ee:01": nowS - 200000,
    "W:aa:bb:cc:dd:ee:02": nowS - 172800,
    "L:123:66786": nowS - 18000,
    "W:legacy:first": nowS - 7200,
    "W:legacy:seen": nowS - 3600,
    "W:stale:both": nowS - 200000
  };
  TM.on = false;
  canvasOps = [];
  timeline(contacts, []);

  var contactRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#2dccd3" && o.y === 25 && o.w === 3 && o.h === 14;
  });

  console.log(JSON.stringify({
    count: contactRects.length,
    xs: contactRects.map(function(o) { return o.x; }),
    expectedXs: [
      expectedPx(nowS - 180) - 1,
      expectedPx(nowS - 1200) - 1,
      expectedPx(nowS - 600) - 1,
      expectedPx(nowS - 7200) - 1,
      expectedPx(nowS - 3600) - 1
    ],
    seenPreserved: {
      wifi1: seen["W:aa:bb:cc:dd:ee:01"] === nowS - 200000,
      lte: seen["L:123:66786"] === nowS - 18000
    }
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["count"], 5)
        for got, exp in zip(res["xs"], res["expectedXs"]):
            self.assertAlmostEqual(got, exp, places=2)
        self.assertTrue(res["seenPreserved"]["wifi1"])
        self.assertTrue(res["seenPreserved"]["lte"])

    def test_tmCons_sets_replayed_last_and_timeline_plots_replay_timestamp(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  var nowS = NOW / 1000;
  var tw = nowS - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  var replayT = nowS - 3600 * 6;
  var wifiSampleT = replayT - 45;
  var lteSampleT = replayT - 120;
  var liveCons = [
    { key: "W:11:22:33:44:55:66", skey: "w:11:22:33:44:55:66", first: nowS - 250000, last: nowS - 30, sig: -55 },
    { key: "L:42:66786", skey: "c:42", first: nowS - 14400, last: nowS - 15, sig: -88 }
  ];
  seen = {
    "W:11:22:33:44:55:66": nowS - 250000,
    "L:42:66786": nowS - 14400
  };
  TM.on = true;
  TM.t = replayT;
  TM_HISTS = {
    "w:11:22:33:44:55:66": [[wifiSampleT, -63], [nowS - 30, -55]],
    "c:42": [[lteSampleT, -94], [nowS - 15, -88]]
  };

  var replayed = tmCons(liveCons);
  canvasOps = [];
  timeline(replayed, []);

  var contactRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && (o.fillStyle === "#2dccd3" || o.fillStyle === "rgba(45,204,211,0.28)") && o.y === 25 && o.w === 3 && o.h === 14;
  });

  // Fallback when TM_HISTS and HISTS are null: tmCons returns cons unchanged
  TM_HISTS = null;
  HISTS = null;
  var fallbackCons = tmCons(liveCons);
  canvasOps = [];
  timeline(fallbackCons, []);
  var fallbackRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "rgba(45,204,211,0.28)" && o.y === 25 && o.w === 3 && o.h === 14;
  });

  console.log(JSON.stringify({
    replayedCount: replayed.length,
    replayedKeys: replayed.map(function(c) { return c.key; }),
    replayedFirsts: replayed.map(function(c) { return c.first; }),
    replayedLasts: replayed.map(function(c) { return c.last; }),
    expectedFirsts: [nowS - 250000, nowS - 14400],
    expectedLasts: [wifiSampleT, lteSampleT],
    rectXs: contactRects.map(function(o) { return o.x; }),
    rectStyles: contactRects.map(function(o) { return o.fillStyle; }),
    expectedRectXs: [expectedPx(wifiSampleT) - 1, expectedPx(lteSampleT) - 1],
    liveUnmutated: liveCons[0].last === nowS - 30 && liveCons[1].last === nowS - 15,
    fallbackSameRef: fallbackCons === liveCons,
    fallbackRectCount: fallbackRects.length
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["replayedCount"], 2)
        self.assertEqual(res["replayedKeys"], ["W:11:22:33:44:55:66", "L:42:66786"])
        self.assertEqual(res["replayedFirsts"], res["expectedFirsts"])
        self.assertEqual(res["replayedLasts"], res["expectedLasts"])
        for got, exp in zip(res["rectXs"], res["expectedRectXs"]):
            self.assertAlmostEqual(got, exp, places=2)
        self.assertEqual(res["rectStyles"], ["#2dccd3", "#2dccd3"])
        self.assertTrue(res["liveUnmutated"])
        self.assertTrue(res["fallbackSameRef"])
        self.assertEqual(res["fallbackRectCount"], 2)

    def test_tmCons_enforces_causal_timestamp_bounds(self):
        script = _build_harness_prefix() + """
(function() {
  var nowS = NOW / 1000;
  var replayT = nowS - 3600 * 3;
  var liveCons = [
    { key: "W:future-only-1", skey: "w:future-only-1", first: replayT + 1, last: nowS - 10, sig: -48 },
    { key: "W:future-only-120", skey: "w:future-only-120", first: replayT + 120, last: nowS - 10, sig: -50 },
    { key: "W:stale-301", skey: "w:stale-301", first: replayT - 600, last: nowS - 10, sig: -82 },
    { key: "W:exact-t", skey: "w:exact-t", first: replayT - 600, last: nowS - 10, sig: -55 },
    { key: "W:exact-300", skey: "w:exact-300", first: replayT - 600, last: nowS - 10, sig: -79 },
    { key: "W:dual-sided", skey: "w:dual-sided", first: replayT - 600, last: nowS - 10, sig: -44 },
    { key: "W:malformed-mixed", skey: "w:malformed-mixed", first: replayT - 600, last: nowS - 10, sig: -60 },
    { key: "W:malformed-only", skey: "w:malformed-only", first: replayT - 600, last: nowS - 10, sig: -60 }
  ];
  TM.on = true;
  TM.t = replayT;
  TM_HISTS = {
    "w:future-only-1": [[replayT + 1, -48], [replayT + 60, -49]],
    "w:future-only-120": [[replayT + 120, -50]],
    "w:stale-301": [[replayT - 301, -82]],
    "w:exact-t": [[replayT - 120, -61], [replayT, -52], [replayT + 1, -40]],
    "w:exact-300": [[replayT - 301, -85], [replayT - 300, -78], [replayT + 10, -42]],
    "w:dual-sided": [[replayT - 200, -71], [replayT + 5, -45]],
    "w:malformed-mixed": [null, [], [NaN, -60], [Infinity, -60], ["bad", -60], [replayT - 50, -66], [replayT + 1, -40]],
    "w:malformed-only": [null, [], [NaN, -60], [Infinity, -60], [-Infinity, -60], ["123", -60]]
  };

  var replayed = tmCons(liveCons);

  TM.on = false;
  var liveResult = tmCons(liveCons);

  console.log(JSON.stringify({
    replayT: replayT,
    replayed: replayed.map(function(c) {
      return { key: c.key, last: c.last, sig: c.sig, age: c._age };
    }),
    liveSameRef: liveResult === liveCons
  }));
})();
"""
        res = _run_node(script)
        replay_t = res["replayT"]
        self.assertEqual(
            res["replayed"],
            [
                {"key": "W:exact-t", "last": replay_t, "sig": -52, "age": 0},
                {"key": "W:malformed-mixed", "last": replay_t - 50, "sig": -66, "age": 50},
                {"key": "W:dual-sided", "last": replay_t - 200, "sig": -71, "age": 200},
                {"key": "W:exact-300", "last": replay_t - 300, "sig": -78, "age": 300},
            ],
        )
        self.assertTrue(res["liveSameRef"])

    def test_timeline_filters_and_bounds_cellcounts_at_hour_boundaries(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  // Set NOW to :40 past an exact hour (2400s into the hour)
  var baseHour = Math.floor((FIXED_NOW_MS / 1000) / 3600) * 3600;
  NOW = (baseHour + 2400) * 1000;
  var nowS = NOW / 1000;
  var tw = nowS - 86400; // (baseHour - 86400) + 2400
  var oldestHour = baseHour - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  HIST = {
    cellcounts: [
      null,
      [],
      [NaN, 2],
      [Infinity, 2],
      [baseHour - 7200, 0],
      [baseHour - 7200, -1],
      [oldestHour - 3600, 4],     // stale: ends before tw
      [tw - 3600, 3],             // stale boundary: hs + 3600 === tw
      [oldestHour, 3],            // valid partial oldest hour at :40 -> visible [tw, oldestHour+3600], mid = tw+600
      [baseHour - 14400, 2],      // full interior hour -> mid = hs+1800
      [baseHour, 5],              // valid partial current hour -> visible [baseHour, nowS], mid = baseHour+1200
      [nowS + 60, 2]              // future: hs > nowS
    ]
  };
  TM.on = false;
  canvasOps = [];
  timeline([], []);

  var bars = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#009ca6" && o.y === 34 && o.w === 5;
  });

  // Also test 1-minute partial slices right at -24H and NOW to verify clamping to [59, W-27] -> x in [57, W-29]
  HIST = {
    cellcounts: [
      [tw - 3540, 2],             // 1-minute visible slice [tw, tw+60], mid = tw+30 -> px ~ 56.60 -> clamp hq=59 -> x=57
      [nowS - 60, 2]              // 1-minute visible slice [nowS-60, nowS], mid = nowS-30 -> px ~ W-24.60 -> clamp hq=W-27 -> x=W-29
    ]
  };
  canvasOps = [];
  timeline([], []);
  var edgeBars = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#009ca6" && o.y === 34 && o.w === 5;
  });

  console.log(JSON.stringify({
    barCount: bars.length,
    barXs: bars.map(function(o) { return o.x; }),
    barHs: bars.map(function(o) { return o.h; }),
    expectedBarXs: [
      expectedPx(tw + 600) - 2,
      expectedPx(baseHour - 14400 + 1800) - 2,
      expectedPx(baseHour + 1200) - 2
    ],
    allClearOfDivider: bars.every(function(o) { return o.x >= 57 && (o.x + o.w) <= W - 24; }),
    edgeBarCount: edgeBars.length,
    edgeBarXs: edgeBars.map(function(o) { return o.x; }),
    expectedEdgeBarXs: [57, W - 29]
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["barCount"], 3)
        self.assertEqual(res["barHs"], [5, 4, 7])
        self.assertTrue(res["allClearOfDivider"])
        for got, exp in zip(res["barXs"], res["expectedBarXs"]):
            self.assertAlmostEqual(got, exp, places=2)
        self.assertEqual(res["edgeBarCount"], 2)
        for got, exp in zip(res["edgeBarXs"], res["expectedEdgeBarXs"]):
            self.assertAlmostEqual(got, exp, places=2)

    def test_timeline_uniform_future_dimming_and_24h_rx_preservation(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        render_block = _extract_js_block(html, "function renderHud(){", "function shortSt(")
        timeline_block = _extract_js_block(html, "function timeline(cons,alerts){", "function renderWifi()")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var t0 = 0;
var VIEW = "hud";
var DIRTY = {{ hud: true, wifi: true, lte: true, alr: true, fx: true }};
var IS_CACHED = false, CACHE_TS = 0, lastMsg = FIXED_NOW_MS;
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}}, OCC = {{}}, PRES = 0, INS = null, WATCH = {{}};
var document = {{ hidden: false }};
var window = {{}};
var canvasOps = [];
var mockCtx = {{
  fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", _path: [],
  fillRect: function(x, y, w, h) {{ canvasOps.push({{ op: "fillRect", fillStyle: this.fillStyle, x: x, y: y, w: w, h: h }}); }},
  fillText: function(txt, x, y) {{ canvasOps.push({{ op: "fillText", fillStyle: this.fillStyle, txt: txt, x: x, y: y }}); }},
  measureText: function(txt) {{ return {{ width: String(txt).length * 5.5 }}; }},
  beginPath: function() {{ this._path = []; }},
  moveTo: function(x, y) {{ this._path.push(["M", x, y]); }},
  lineTo: function(x, y) {{ this._path.push(["L", x, y]); }},
  stroke: function() {{ canvasOps.push({{ op: "stroke", strokeStyle: this.strokeStyle, lineWidth: this.lineWidth, path: this._path.slice() }}); }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{ id: id, width: 1818, height: 58, style: {{}}, textContent: "", value: 0, className: "",
      setAttribute: function() {{}}, getContext: function() {{ return mockCtx; }} }};
  }}
  return domNodes[id];
}}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
function shortSt(x) {{ return String(x || "-"); }}
function updateHudRibbon() {{}}
function alertSound() {{}}
function renderFoot() {{}}
function reconcileCb() {{}}
function occStrip() {{}}
function reconcileAlrBox() {{}}
function updateHudPTiles() {{}}
function spark() {{}}
function updateHudScope() {{}}
function renderActiveView() {{ if (VIEW === "hud" && DIRTY.hud) {{ DIRTY.hud = false; renderHud(); }} }}
{ago_block}
{norm_block}
{tm_block}
{render_block}
{timeline_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 7200; // -120m
  var baseHour = Math.floor(nowS / 3600) * 3600;
  M = {{
    state: {{
      lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 20480,
      lte_cells: [
        {{ pci: 101, earfcn: 600, rsrp: -85, t: nowS - 18 * 3600 }},
        {{ pci: 202, earfcn: 600, rsrp: -90, t: nowS - 4 * 3600 }}
      ]
    }},
    wifi: [
      {{ bssid: "aa:bb:cc:00:00:01", ssid: "AP_PAST", mhz: 2437, chan: 6, rssi: -60, first: nowS - 20 * 3600, last: replayT - 30 }},
      {{ bssid: "aa:bb:cc:00:00:02", ssid: "AP_LIVE", mhz: 5180, chan: 36, rssi: -55, first: nowS - 10 * 3600, last: nowS - 120 }}
    ],
    watchdog: {{
      alerts: [
        {{ ts: new Date((replayT - 1800) * 1000).toISOString(), rule: "PAST_ALR", sev: "HIGH" }},
        {{ ts: new Date((replayT + 3600) * 1000).toISOString(), rule: "FUTURE_ALR", sev: "HIGH" }}
      ]
    }},
    phy: {{ last_rssi: -70, vals: [-70, -71] }},
    ring: [1, 2, 3]
  }};
  HIST = {{
    cellcounts: [
      [baseHour - 5 * 3600, 3], // past hour
      [baseHour - 1 * 3600, 4]  // future hour relative to -120m
    ]
  }};
  TM_HISTS = {{
    "w:aa:bb:cc:00:00:01": [[replayT - 30, -64], [nowS - 60, -60]],
    "w:aa:bb:cc:00:00:02": [[replayT + 60, -58], [nowS - 120, -55]]
  }};
  TM.on = true;
  TM.t = replayT;
  TM.deep = true;
  canvasOps = [];
  render();

  var rxPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "#2dccd3"; }});
  var rxFut = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "rgba(45,204,211,0.28)"; }});
  var allRx = rxPast.concat(rxFut);
  var rxXs = allRx.map(function(o) {{ return o.x; }});
  var rxSpanPx = Math.max.apply(null, rxXs) - Math.min.apply(null, rxXs);

  var alrPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.w === 6 && o.fillStyle === "#e21b79"; }});
  var alrFut = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.w === 6 && o.fillStyle === "rgba(226,27,121,0.28)"; }});
  var ccPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 34 && o.w === 5 && o.fillStyle === "#009ca6"; }});
  var ccFut = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 34 && o.w === 5 && o.fillStyle === "rgba(0,156,166,0.28)"; }});

  // Verify fonts.ready-style redraw passing _renderCons also preserves the full 24h RX span
  canvasOps = [];
  timeline(_renderCons || normContacts(), (M.watchdog && M.watchdog.alerts) || []);
  var frRxPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "#2dccd3"; }});
  var frRxFut = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "rgba(45,204,211,0.28)"; }});
  var frRxXs = frRxPast.concat(frRxFut).map(function(o) {{ return o.x; }});
  var frRxSpanPx = Math.max.apply(null, frRxXs) - Math.min.apply(null, frRxXs);

  // Switch back to LIVE and verify full intensity across all series
  canvasOps = [];
  tmLive();
  var liveRxPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "#2dccd3"; }});
  var liveRxFut = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 25 && o.w === 3 && o.h === 14 && o.fillStyle === "rgba(45,204,211,0.28)"; }});
  var liveAlrPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.w === 6 && o.fillStyle === "#e21b79"; }});
  var liveCcPast = canvasOps.filter(function(o) {{ return o.op === "fillRect" && o.y === 34 && o.w === 5 && o.fillStyle === "#009ca6"; }});

  console.log(JSON.stringify({{
    rxPastCount: rxPast.length,
    rxFutCount: rxFut.length,
    rxSpanPx: rxSpanPx,
    frRxPastCount: frRxPast.length,
    frRxFutCount: frRxFut.length,
    frRxSpanPx: frRxSpanPx,
    alrPastCount: alrPast.length,
    alrFutCount: alrFut.length,
    ccPastCount: ccPast.length,
    ccFutCount: ccFut.length,
    liveRxPastCount: liveRxPast.length,
    liveRxFutCount: liveRxFut.length,
    liveAlrPastCount: liveAlrPast.length,
    liveCcPastCount: liveCcPast.length
  }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["rxPastCount"], 3)
        self.assertEqual(res["rxFutCount"], 1)
        # 18h span across 24h (~1300px) proves 24h RX span is preserved rather than collapsed onto TM.t
        self.assertGreater(res["rxSpanPx"], 1000.0)
        self.assertEqual(res["frRxPastCount"], 3)
        self.assertEqual(res["frRxFutCount"], 1)
        self.assertGreater(res["frRxSpanPx"], 1000.0)
        self.assertEqual(res["alrPastCount"], 1)
        self.assertEqual(res["alrFutCount"], 1)
        self.assertEqual(res["ccPastCount"], 1)
        self.assertEqual(res["ccFutCount"], 1)
        # Live mode restores full intensity for all bars
        self.assertEqual(res["liveRxPastCount"], 4)
        self.assertEqual(res["liveRxFutCount"], 0)
        self.assertEqual(res["liveAlrPastCount"], 2)
        self.assertEqual(res["liveCcPastCount"], 2)

    def test_replay_alerts_kpi_tiles_occStrip_and_ages(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _HUD_SVG_NS=")
        is_valid_sig_block = _extract_js_block(html, "function isValidSig(", "function createCbRow(")
        hud_block = _extract_js_block(html, "function updateCbRow(", "function shortSt(")
        occ_block = _extract_js_block(html, "var _hudOccSlots=null;", "var cbEl=$(\"cb\");")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var t0 = 0, VIEW = "hud", IS_CACHED = false, CACHE_TS = 0, lastMsg = FIXED_NOW_MS;
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}}, INS = null, WATCH = {{}};
var OCC = {{ "2.4G": 11, "SUB5": 3, "5G": 7 }}, PRES = 42;
var HUD_HOVER = null;
var window = {{ ACKS: {{}} }};
function makeNode(tag) {{
  var n = {{
    tagName: tag, nodeType: 1, className: "", style: {{}}, attrs: {{}}, children: [], parentNode: null,
    nodeValue: "", textContent: "",
    classList: {{
      add: function(c) {{ var parts = n.className ? n.className.split(" ") : []; if (parts.indexOf(c) < 0) {{ parts.push(c); n.className = parts.join(" "); }} }},
      remove: function(c) {{ var parts = n.className ? n.className.split(" ") : []; n.className = parts.filter(function(p) {{ return p && p !== c; }}).join(" "); }},
      contains: function(c) {{ return (n.className ? n.className.split(" ") : []).indexOf(c) >= 0; }}
    }},
    setAttribute: function(k, v) {{ n.attrs[k] = String(v); }},
    removeAttribute: function(k) {{ delete n.attrs[k]; }},
    appendChild: function(ch) {{
      if (ch.parentNode) ch.parentNode.removeChild(ch);
      ch.parentNode = n; n.children.push(ch); return ch;
    }},
    removeChild: function(ch) {{
      var idx = n.children.indexOf(ch);
      if (idx >= 0) {{ n.children.splice(idx, 1); ch.parentNode = null; }}
      return ch;
    }},
    insertBefore: function(ch, ref) {{
      if (ch.parentNode) ch.parentNode.removeChild(ch);
      ch.parentNode = n;
      var idx = ref ? n.children.indexOf(ref) : -1;
      if (idx >= 0) n.children.splice(idx, 0, ch);
      else n.children.push(ch);
      return ch;
    }}
  }};
  Object.defineProperty(n, "firstChild", {{ get: function() {{ return n.children[0] || null; }} }});
  Object.defineProperty(n, "nextSibling", {{ get: function() {{
    if (!n.parentNode) return null;
    var idx = n.parentNode.children.indexOf(n);
    return (idx >= 0 && idx + 1 < n.parentNode.children.length) ? n.parentNode.children[idx + 1] : null;
  }} }});
  return n;
}}
var document = {{
  hidden: false,
  createElement: function(t) {{ return makeNode(t); }},
  createTextNode: function(txt) {{ var t = makeNode("#text"); t.nodeType = 3; t.nodeValue = String(txt); return t; }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{ domNodes[id] = makeNode("div"); domNodes[id].id = id; }}
  return domNodes[id];
}}
var _cbPool = {{}}, _cbQuiet = null, _cbInit = false;
var _alrPool = {{}}, _alrQuiet = null, _alrInit = false;
function createCbRow() {{
  var el = makeNode("div"), nw = makeNode("span"), wk = makeNode("span"), idEl = makeNode("span"), id2 = makeNode("span");
  var sf = makeNode("div"), sv = makeNode("div"), tr = makeNode("span");
  var spSvg = makeNode("svg"), spLine = makeNode("line"), spPath = makeNode("path");
  spSvg.appendChild(spLine); spSvg.appendChild(spPath); el.appendChild(spSvg);
  var rdNode = document.createTextNode(""), roNode = document.createTextNode(""), rcNode = document.createTextNode("");
  var rtTxt = document.createTextNode(""), idNode = document.createTextNode(""), id2Node = document.createTextNode("");
  var rfTxt = document.createTextNode(""), svTxt = document.createTextNode(""), trNode = document.createTextNode("");
  return {{
    el: el, nw: nw, wk: wk, idEl: idEl, id2: id2, sf: sf, sv: sv, tr: tr,
    spSvg: spSvg, spLine: spLine, spPath: spPath,
    rtTxt: rtTxt, idNode: idNode, id2Node: id2Node, rfTxt: rfTxt, svTxt: svTxt,
    trNode: trNode, rdNode: rdNode, roNode: roNode, rcNode: rcNode,
    skey: null, isNew: false, type: null, isWatch: false, idVal: null, isHidden: false,
    id2Val: "", hasId2: false, freq: null, sigValid: null, sigCls: "sigfill weak",
    sigW: "0%", sigTxt: null, trShow: false, trCls: "tr", trTxt: "", rdTxt: null, roTxt: null, srcTxt: null
  }};
}}
function midMac(s) {{ return String(s || ""); }}
function updateSparkNode() {{}}
function trendBadge() {{ return null; }}
function shortSt(x) {{ return String(x || "-"); }}
function updateHudRibbon() {{}}
function alertSound() {{}}
function renderFoot() {{}}
function spark() {{}}
function timeline() {{}}
function updateHudScope() {{}}
var lastPTiles = null;
function updateHudPTiles(pv) {{ lastPTiles = pv; }}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
function renderActiveView() {{ if (VIEW === "hud" && DIRTY.hud) {{ DIRTY.hud = false; renderHud(); }} }}
{ago_block}
{norm_block}
{tm_block}
{is_valid_sig_block}
{hud_block}
{occ_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 7200; // -120m
  M = {{
    state: {{
      lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 51200,
      lte_cells: [
        {{ pci: 101, earfcn: 600, rsrp: -84, t: nowS - 10, src: "diag" }}
      ]
    }},
    wifi: [
      {{ bssid: "aa:bb:cc:00:00:01", ssid: "AP24", mhz: 2437, chan: 6, rssi: -60, first: replayT - 600, last: nowS - 5 }},
      {{ bssid: "aa:bb:cc:00:00:02", ssid: "APSUB5", mhz: 3600, chan: 1, rssi: -65, first: replayT - 100000, last: nowS - 5 }},
      {{ bssid: "aa:bb:cc:00:00:03", ssid: "AP5G", mhz: 5180, chan: 36, rssi: -55, first: replayT - 1200, last: nowS - 5 }}
    ],
    watchdog: {{
      alerts: [
        {{ ts: new Date((replayT - 5000) * 1000).toISOString(), rule: "OLD_PAST", sev: "INFO" }},
        {{ ts: new Date((replayT - 300) * 1000).toISOString(), rule: "FRESH_PAST", sev: "HIGH" }},
        {{ ts: new Date((replayT + 1800) * 1000).toISOString(), rule: "FUTURE_LEAK", sev: "HIGH" }}
      ]
    }},
    phy: {{ last_rssi: -62, vals: [-62, -63] }},
    ring: [1, 2, 3, 4, 5]
  }};
  HIST = {{
    phy: [
      [replayT - 600, -78],
      [replayT - 60, -74],
      [replayT + 1200, -61]
    ]
  }};
  TM_HISTS = {{
    "c:101": [[replayT - 20, -86]],
    "w:aa:bb:cc:00:00:01": [[replayT - 30, -63]],
    "w:aa:bb:cc:00:00:02": [[replayT - 40, -67]],
    "w:aa:bb:cc:00:00:03": [[replayT - 15, -59]]
  }};
  TM.on = true;
  TM.t = replayT;
  TM.deep = true;
  render();

  var replayPTiles = lastPTiles;
  var replayAlrCount = $("alrCount").textContent;
  var replayAlrRules = Object.keys(_alrPool).map(function(k) {{ return _alrPool[k].ruleVal; }}).sort();
  var freshAlrKey = Object.keys(_alrPool).filter(function(k) {{ return _alrPool[k].ruleVal === "FRESH_PAST"; }})[0];
  var replayAlrAge = _alrPool[freshAlrKey].atTxt;
  var ap24Row = _cbPool["W:aa:bb:cc:00:00:01"];
  var apSub5Row = _cbPool["W:aa:bb:cc:00:00:02"];
  var ap24ReplayIsNew = ap24Row.isNew;
  var ap24ReplayFirst = ap24Row.rdTxt;
  var ap24ReplayLast = ap24Row.roTxt;
  var apSub5ReplayIsNew = apSub5Row.isNew;
  var replayOcc = {{
    b24: _hudOccSlots.bars[0].val,
    bSub5: _hudOccSlots.bars[1].val,
    b5: _hudOccSlots.bars[2].val,
    pres: _hudOccSlots.presVal
  }};

  // Test replay when no HIST.phy exists <= TM.t
  HIST = {{ phy: [[replayT + 600, -65]] }};
  renderHud();
  var noPhyTile = lastPTiles[0][1];

  // Switch back to LIVE
  HIST = {{ phy: [[replayT - 60, -74], [nowS - 10, -62]] }};
  tmLive();
  var livePTiles = lastPTiles;
  var liveAlrRules = Object.keys(_alrPool).map(function(k) {{ return _alrPool[k].ruleVal; }}).sort();
  var liveOcc = {{
    b24: _hudOccSlots.bars[0].val,
    bSub5: _hudOccSlots.bars[1].val,
    b5: _hudOccSlots.bars[2].val,
    pres: _hudOccSlots.presVal
  }};
  var ap24LiveFirst = _cbPool["W:aa:bb:cc:00:00:01"].rdTxt;

  console.log(JSON.stringify({{
    agoAtCheck: agoAt(replayT - 45, replayT),
    replayPTiles: replayPTiles,
    noPhyTile: noPhyTile,
    replayAlrCount: replayAlrCount,
    replayAlrRules: replayAlrRules,
    replayAlrAge: replayAlrAge,
    ap24IsNew: ap24ReplayIsNew,
    ap24First: ap24ReplayFirst,
    ap24Last: ap24ReplayLast,
    apSub5IsNew: apSub5ReplayIsNew,
    ap24LiveFirst: ap24LiveFirst,
    replayOcc: replayOcc,
    livePTiles: livePTiles,
    liveAlrRules: liveAlrRules,
    liveOcc: liveOcc
  }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["agoAtCheck"], "45s")
        self.assertEqual(res["replayPTiles"], [
            ["PHY dBm", -74, "accent"],
            ["DIAG KB", "-", ""],
            ["RING", "-", ""],
            ["EMITTERS", 4, ""],
            ["ALERTS", 2, "hot"],
        ])
        self.assertEqual(res["noPhyTile"], "-")
        self.assertEqual(res["replayAlrCount"], "2 EVENTS · SCROLL")
        self.assertEqual(res["replayAlrRules"], ["FRESH_PAST", "OLD_PAST"])
        self.assertEqual(res["replayAlrAge"], "5m")
        self.assertTrue(res["ap24IsNew"])
        self.assertEqual(res["ap24First"], "10m")
        self.assertEqual(res["ap24Last"], "30s")
        self.assertFalse(res["apSub5IsNew"])
        self.assertEqual(res["ap24LiveFirst"], "2.2h")
        self.assertEqual(res["replayOcc"], {"b24": "1", "bSub5": "1", "b5": "1", "pres": "-"})
        self.assertEqual(res["livePTiles"], [
            ["PHY dBm", -62, "accent"],
            ["DIAG KB", "50", ""],
            ["RING", 5, ""],
            ["EMITTERS", 4, ""],
            ["ALERTS", 3, ""],
        ])
        self.assertEqual(res["liveAlrRules"], ["FRESH_PAST", "FUTURE_LEAK", "OLD_PAST"])
        self.assertEqual(res["liveOcc"], {"b24": "11", "bSub5": "3", "b5": "7", "pres": "42"})

    def test_tm_phy_at_staleness_cutoff_and_hud_outage(self):
        html = _read_index_html()
        phy_src = _extract_js_block(html, "var TM_PHY_MAX_AGE_S=", "var _renderCons=null")
        # Chrome 56 ES5 syntax compliance (matching test_hud_sparkline_scaling_and_tm.py)
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
            (r"\.startsWith\b", "String.prototype.startsWith"),
            (r"\.\.\.", "spread/rest operator"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, phy_src),
                f"ES5 violation ({label}) found in tmPhyAt",
            )
        acorn_bin = shutil.which("acorn")
        if acorn_bin:
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=phy_src,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on tmPhyAt: {proc.stderr}",
            )

        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _HUD_SVG_NS=")
        is_valid_sig_block = _extract_js_block(html, "function isValidSig(", "function createCbRow(")
        hud_block = _extract_js_block(html, "function updateCbRow(", "function shortSt(")
        occ_block = _extract_js_block(html, "var _hudOccSlots=null;", "var cbEl=$(\"cb\");")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var t0 = 0, VIEW = "hud", IS_CACHED = false, CACHE_TS = 0, lastMsg = FIXED_NOW_MS;
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}}, INS = null, WATCH = {{}};
var OCC = {{}}, PRES = 0, HUD_HOVER = null;
var window = {{ ACKS: {{}} }};
function makeNode(tag) {{
  var n = {{
    tagName: tag, nodeType: 1, className: "", style: {{}}, attrs: {{}}, children: [], parentNode: null,
    nodeValue: "", textContent: "",
    classList: {{
      add: function() {{}},
      remove: function() {{}},
      contains: function() {{ return false; }}
    }},
    setAttribute: function(k, v) {{ n.attrs[k] = String(v); }},
    removeAttribute: function(k) {{ delete n.attrs[k]; }},
    appendChild: function(ch) {{ ch.parentNode = n; n.children.push(ch); return ch; }},
    removeChild: function(ch) {{ var i = n.children.indexOf(ch); if (i >= 0) n.children.splice(i, 1); ch.parentNode = null; return ch; }},
    insertBefore: function(ch) {{ return n.appendChild(ch); }}
  }};
  Object.defineProperty(n, "firstChild", {{ get: function() {{ return n.children[0] || null; }} }});
  Object.defineProperty(n, "nextSibling", {{ get: function() {{ return null; }} }});
  return n;
}}
var document = {{
  hidden: false,
  createElement: function(t) {{ return makeNode(t); }},
  createTextNode: function(txt) {{ var t = makeNode("#text"); t.nodeType = 3; t.nodeValue = String(txt); return t; }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{ domNodes[id] = makeNode("div"); domNodes[id].id = id; }}
  return domNodes[id];
}}
var _cbPool = {{}}, _cbQuiet = null, _cbInit = false;
var _alrPool = {{}}, _alrQuiet = null, _alrInit = false;
function createCbRow() {{ return {{ el: makeNode("div") }}; }}
function midMac(s) {{ return String(s || ""); }}
function updateSparkNode() {{}}
function trendBadge() {{ return null; }}
function shortSt(x) {{ return String(x || "-"); }}
function updateHudRibbon() {{}}
function alertSound() {{}}
function renderFoot() {{}}
function spark() {{}}
function timeline() {{}}
function updateHudScope() {{}}
var lastPTiles = null;
function updateHudPTiles(pv) {{ lastPTiles = pv; }}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
function renderActiveView() {{ if (VIEW === "hud" && DIRTY.hud) {{ DIRTY.hud = false; renderHud(); }} }}
{ago_block}
{norm_block}
{tm_block}
{is_valid_sig_block}
{hud_block}
{occ_block}
(function() {{
  var baseTs = 1765900000;
  M = {{
    state: {{ lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 10240, lte_cells: [] }},
    wifi: [],
    watchdog: {{ alerts: [] }},
    phy: {{ last_rssi: -62, vals: [-62] }},
    ring: [1]
  }};
  HIST = {{
    phy: [
      [baseTs, -78],
      [baseTs + 100000, -55]
    ]
  }};
  TM.on = true;
  TM.deep = true;

  var ages = [0, 217, 434, 1800, 1801, 64800];
  var phyAtByAge = {{}};
  var hudTileByAge = {{}};
  for (var i = 0; i < ages.length; i++) {{
    var age = ages[i];
    TM.t = baseTs + age;
    phyAtByAge[String(age)] = tmPhyAt(TM.t);
    renderHud();
    hudTileByAge[String(age)] = lastPTiles[0][1];
  }}

  // Custom maxAgeSec and invalid maxAgeSec fallback
  var customFresh = tmPhyAt(baseTs + 300, 300);
  var customStale = tmPhyAt(baseTs + 301, 300);
  var customZeroExact = tmPhyAt(baseTs, 0);
  var customZeroMiss = tmPhyAt(baseTs + 1, 0);
  var invalidMaxAgeFallback = tmPhyAt(baseTs + 1800, NaN);
  var negMaxAgeFallback = tmPhyAt(baseTs + 1801, -5);

  // Non-finite / missing t
  var nonFiniteResults = [
    tmPhyAt(NaN),
    tmPhyAt(Infinity),
    tmPhyAt(-Infinity),
    tmPhyAt(null),
    tmPhyAt(undefined),
    tmPhyAt("1765900000")
  ];

  // Missing HIST / empty HIST.phy / null-value sample
  HIST = {{ phy: [[baseTs, null], [baseTs + 10, NaN]] }};
  var invalidSamplesResult = tmPhyAt(baseTs + 20);
  HIST = {{ phy: [] }};
  var emptyPhyResult = tmPhyAt(baseTs + 20);
  HIST = null;
  var nullHistResult = tmPhyAt(baseTs + 20);

  // Live mode remains unchanged
  TM.on = false;
  TM.t = 0;
  renderHud();
  var livePhyTile = lastPTiles[0][1];

  console.log(JSON.stringify({{
    maxAgeConst: TM_PHY_MAX_AGE_S,
    phyAtByAge: phyAtByAge,
    hudTileByAge: hudTileByAge,
    customFresh: customFresh,
    customStale: customStale,
    customZeroExact: customZeroExact,
    customZeroMiss: customZeroMiss,
    invalidMaxAgeFallback: invalidMaxAgeFallback,
    negMaxAgeFallback: negMaxAgeFallback,
    nonFiniteResults: nonFiniteResults,
    invalidSamplesResult: invalidSamplesResult,
    emptyPhyResult: emptyPhyResult,
    nullHistResult: nullHistResult,
    livePhyTile: livePhyTile
  }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["maxAgeConst"], 1800)
        self.assertEqual(res["phyAtByAge"], {
            "0": -78,
            "217": -78,
            "434": -78,
            "1800": -78,
            "1801": None,
            "64800": None,
        })
        self.assertEqual(res["hudTileByAge"], {
            "0": -78,
            "217": -78,
            "434": -78,
            "1800": -78,
            "1801": "-",
            "64800": "-",
        })
        self.assertEqual(res["customFresh"], -78)
        self.assertIsNone(res["customStale"])
        self.assertEqual(res["customZeroExact"], -78)
        self.assertIsNone(res["customZeroMiss"])
        self.assertEqual(res["invalidMaxAgeFallback"], -78)
        self.assertIsNone(res["negMaxAgeFallback"])
        self.assertEqual(res["nonFiniteResults"], [None, None, None, None, None, None])
        self.assertIsNone(res["invalidSamplesResult"])
        self.assertIsNone(res["emptyPhyResult"])
        self.assertIsNone(res["nullHistResult"])
        self.assertEqual(res["livePhyTile"], -62)

    def test_spark_replay_slicing_axis_anchor_and_nodata(self):
        script = _build_harness_prefix() + """
(function() {
  var nowS = NOW / 1000;
  var replayT = nowS - 7200; // -120m

  // 1. Replay with >=2 HIST.phy and hist samples <= TM.t, plus future samples and live M.phy.vals
  TM.on = true;
  TM.t = replayT;
  M.phy = { last_rssi: -50, vals: [-50, -51, -52, -53, -54, -55] };
  HIST = {
    phy: [
      [replayT - 1800, -82],
      [replayT - 900, -78],
      [replayT - 30, -75],
      [replayT + 1800, -52],
      [nowS - 10, -50]
    ]
  };
  hist = [
    [replayT - 1800, 10, 2],
    [replayT - 600, 20, 3],
    [replayT + 1800, 999, 5]
  ];
  canvasOps = [];
  spark();

  var replayPhyStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; });
  var replayDiagStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; });
  var replayAxisTexts = canvasOps.filter(function(o) { return o.op === "fillText" && o.y === 130; }).map(function(o) { return o.txt; });
  var replayDiagScale = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#ff4d9e" && o.x === 6; }).map(function(o) { return o.txt; });

  // 2. Replay when <2 samples exist before TM.t -> explicit NO REPLAY DATA state, no PHY/DIAG strokes
  HIST = { phy: [[replayT - 60, -75], [replayT + 1200, -55]] };
  hist = [[replayT - 60, 10, 1], [replayT + 1200, 50, 2]];
  canvasOps = [];
  spark();
  var noDataPhy = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; });
  var noDataDiag = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle.indexOf("226,27,121") >= 0; });
  var noDataTexts = canvasOps.filter(function(o) { return o.op === "fillText" && o.txt.indexOf("NO REPLAY DATA") >= 0; }).map(function(o) { return o.txt; });

  // 3. Return to live -> live M.phy.vals renders again with RECENT SAMPLES axis
  TM.on = false;
  TM.t = 0;
  canvasOps = [];
  spark();
  var livePhy = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3"; });
  var liveAxisTexts = canvasOps.filter(function(o) { return o.op === "fillText" && o.y === 130; }).map(function(o) { return o.txt; });

  console.log(JSON.stringify({
    replayPhyCount: replayPhyStroke.length,
    replayDiagCount: replayDiagStroke.length,
    replayAxisTexts: replayAxisTexts,
    replayDiagScale: replayDiagScale,
    noDataPhyCount: noDataPhy.length,
    noDataDiagCount: noDataDiag.length,
    noDataTexts: noDataTexts,
    livePhyCount: livePhy.length,
    liveAxisTexts: liveAxisTexts
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["replayPhyCount"], 1)
        self.assertEqual(res["replayDiagCount"], 1)
        # Future hist point (999k) must NOT inflate the DIAG scale; maxB should be 20k
        self.assertIn("20k", res["replayDiagScale"])
        # Time ticks are anchored to TM.t (not live NOW, so no -2h/-2.5h and no RECENT SAMPLES)
        self.assertTrue(any(t == "NOW" for t in res["replayAxisTexts"]))
        self.assertFalse(any("RECENT" in t for t in res["replayAxisTexts"]))
        self.assertEqual(res["noDataPhyCount"], 0)
        self.assertEqual(res["noDataDiagCount"], 0)
        self.assertEqual(len(res["noDataTexts"]), 1)
        self.assertIn("-120m", res["noDataTexts"][0])
        self.assertEqual(res["livePhyCount"], 1)
        self.assertTrue(any("RECENT 6 SAMPLES" in t for t in res["liveAxisTexts"]))

    def _build_drawer_replay_harness(self, include_tschart=True):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        ts_block = _extract_js_block(html, "var TSChart=(function(){", "function fit(){}") if include_tschart else ""
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
        fm_block = _extract_js_block(html, "function fm(){", "setTimeout(function(){if(!document.hidden")
        drawer_block = _extract_js_block(html, "function openDrawer(", "function closeDrawer(){")
        return "\n".join([
            "var FIXED_NOW_MS = 1766000000000;",
            "Date.now = function() { return FIXED_NOW_MS; };",
            "var NOW = FIXED_NOW_MS;",
            "var VIEW = 'hud';",
            "var M = { state: {}, watchdog: { alerts: [] } };",
            "var HISTS = {}, HISTS_REV = 0, HISTS_MINS = 40, HISTS_REQ_ID = 0;",
            "var WATCH = {}, OCC = {}, PRES = 0, INS = null;",
            "var DRAWK = null, DRAW_EVT = null, DW = null, DRAW_REQ_ID = 0, DRAW_PENDING = false, DW_NOTE_DIRTY = false;",
            "var TREND_SLOPE_MAX = 500;",
            "var _LAST_FETCH = {};",
            "function esc(s) { return String(s == null ? '' : s); }",
            "function render() {}",
            "function drawFx2() {}",
            "function drawSigLab() {}",
            "function toast() {}",
            "function clearFieldError() {}",
            "function trendBadge(s) {",
            "  if (typeof s !== 'number' || !isFinite(s) || Math.abs(s) < 2) return null;",
            "  return { dir: s > 0 ? 1 : -1, html: '' };",
            "}",
            "var canvasOps = [];",
            "var mockCtx = {",
            "  fillStyle: '', strokeStyle: '', lineWidth: 1, font: '', _path: [],",
            "  fillRect: function(x, y, w, h) { canvasOps.push({ op: 'fillRect', fillStyle: this.fillStyle, x: x, y: y, w: w, h: h }); },",
            "  strokeRect: function(x, y, w, h) { canvasOps.push({ op: 'strokeRect', strokeStyle: this.strokeStyle, x: x, y: y, w: w, h: h }); },",
            "  fillText: function(txt, x, y) { canvasOps.push({ op: 'fillText', fillStyle: this.fillStyle, txt: String(txt), x: x, y: y }); },",
            "  measureText: function(txt) { return { width: String(txt).length * 6 }; },",
            "  beginPath: function() { this._path = []; },",
            "  moveTo: function(x, y) { this._path.push(['M', x, y]); },",
            "  lineTo: function(x, y) { this._path.push(['L', x, y]); },",
            "  stroke: function() { canvasOps.push({ op: 'stroke', strokeStyle: this.strokeStyle, lineWidth: this.lineWidth, path: this._path.slice() }); }",
            "};",
            "var domNodes = {};",
            "function $(id) {",
            "  if (!domNodes[id]) {",
            "    domNodes[id] = {",
            "      id: id, width: 860, height: 160, style: { display: 'none' },",
            "      textContent: '', innerHTML: '', value: '', attrs: {},",
            "      setAttribute: function(k, v) { this.attrs[k] = v; },",
            "      getContext: function() { return mockCtx; },",
            "      focus: function() {}",
            "    };",
            "  }",
            "  return domNodes[id];",
            "}",
            "var document = { activeElement: null };",
            "var fetchLog = [];",
            "var pendingFetches = [];",
            "function fetch(url) {",
            "  fetchLog.push(url);",
            "  var entry = { url: url, resolve: null, reject: null };",
            "  var p = new Promise(function(res, rej) { entry.resolve = res; entry.reject = rej; });",
            "  pendingFetches.push(entry);",
            "  return p;",
            "}",
            "function popFetch(prefix) {",
            "  for (var i = 0; i < pendingFetches.length; i++) {",
            "    if (pendingFetches[i].url.indexOf(prefix) === 0) return pendingFetches.splice(i, 1)[0];",
            "  }",
            "  return null;",
            "}",
            "function flushMicrotasks() {",
            "  return new Promise(function(resolve) { setImmediate(function() { setImmediate(resolve); }); });",
            "}",
            ago_block,
            ts_block,
            tm_block,
            fm_block,
            drawer_block,
        ])

    def test_drawer_replay_clips_facts_suppresses_live_badges_and_handles_no_history(self):
        script = self._build_drawer_replay_harness(include_tschart=True) + r"""
(function() {
  var nowS = NOW / 1000;
  var replayT = nowS - 7200; // -120m
  INS = {
    contacts: {
      "w:aa:bb:cc:01": { slope: 12, dwell_h: 4.5, close: -39, close_ago: 120 }
    }
  };
  var payload = {
    key: "w:aa:bb:cc:01",
    facts: {
      ssid: "CORP-AP",
      bssid: "aa:bb:cc:01",
      mhz: 2437,
      chan: 6,
      rssi: -42,
      cipher: "WPA2",
      first: replayT - 1800,
      last: nowS - 10
    },
    active_days_7d: 5,
    note: "known ap",
    watch: false,
    hist: [
      [replayT + 120, -42],
      [replayT - 600, -78],
      [replayT - 45, -63]
    ]
  };
  var histSnapshot = JSON.stringify(payload.hist);
  var evt = { rule: "NEW_BSSID", detail: "ch6", t: replayT - 300 };

  // Open drawer while in replay at -120m
  TM.on = true;
  TM.t = replayT;
  openDrawer("w:aa:bb:cc:01", { evt: evt });
  var req = popFetch("/api/contact?");
  req.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(payload); } });
  flushMicrotasks().then(function() {
    var htmlAt120 = $("dwB").innerHTML;

    // Scrub earlier to -128m (before evt at -125m, after earliest sample at -130m)
    TM.t = replayT - 480;
    syncDrawerReplay(false);
    var htmlBeforeEvt = $("dwB").innerHTML;

    // Scrub earlier to -180m (before f.first and all DW.hist samples)
    TM.t = replayT - 3600;
    syncDrawerReplay(false);
    var htmlBeforeFirst = $("dwB").innerHTML;

    // Return to live
    tmLive();
    var htmlLive = $("dwB").innerHTML;

    console.log(JSON.stringify({
      htmlAt120: htmlAt120,
      htmlBeforeEvt: htmlBeforeEvt,
      htmlBeforeFirst: htmlBeforeFirst,
      htmlLive: htmlLive,
      histUnmutated: JSON.stringify(DW.hist) === histSnapshot
    }));
  });
})();
"""
        res = _run_node(script)
        self.assertTrue(res["histUnmutated"])
        # At -120m: historical RSSI (-63), replay-relative ages (30m, 45s), event visible, live rows suppressed
        self.assertIn("-63 dBm", res["htmlAt120"])
        self.assertNotIn("-42 dBm", res["htmlAt120"])
        self.assertIn("30m ago", res["htmlAt120"])
        self.assertIn("45s ago", res["htmlAt120"])
        self.assertIn("NEW_BSSID - ch6", res["htmlAt120"])
        self.assertNotIn("ACTIVE DAYS 7d", res["htmlAt120"])
        self.assertNotIn("TREND 1h", res["htmlAt120"])
        self.assertNotIn("DWELL 24h", res["htmlAt120"])
        self.assertNotIn("CLOSEST", res["htmlAt120"])
        # Before event timestamp: event row gated out, earlier RSSI (-78) shown
        self.assertIn("-78 dBm", res["htmlBeforeEvt"])
        self.assertNotIn("NEW_BSSID", res["htmlBeforeEvt"])
        # Before first sighting and all samples: RSSI, FIRST SEEN, LAST SEEN, EVENT omitted
        self.assertNotIn("RSSI", res["htmlBeforeFirst"])
        self.assertNotIn("FIRST SEEN", res["htmlBeforeFirst"])
        self.assertNotIn("LAST SEEN", res["htmlBeforeFirst"])
        self.assertNotIn("EVENT", res["htmlBeforeFirst"])
        # Live mode restores live RSSI, active days, and INS.contacts rows
        self.assertIn("-42 dBm", res["htmlLive"])
        self.assertIn("ACTIVE DAYS 7d", res["htmlLive"])
        self.assertIn("TREND 1h", res["htmlLive"])
        self.assertIn("DWELL 24h", res["htmlLive"])
        self.assertIn("CLOSEST", res["htmlLive"])

    def test_drawDW_replay_clips_history_anchors_ticks_and_readout(self):
        for include_tschart in (True, False):
            script = self._build_drawer_replay_harness(include_tschart=include_tschart) + r"""
(function() {
  var nowS = NOW / 1000;
  var replayT = nowS - 7200; // -120m
  DW = {
    key: "w:aa:bb:cc:01",
    hist: [
      [replayT - 1200, -82],
      [replayT - 600, -74],
      [replayT - 30, -64],
      [replayT + 600, -35],
      [nowS - 5, -31]
    ]
  };

  // 1. Replay with 3 samples <= TM.t and 2 future samples > TM.t
  TM.on = true;
  TM.t = replayT;
  canvasOps = [];
  drawDW();
  var replayStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#FF4F00"; });
  var replayReadout = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#00FFCC"; }).map(function(o) { return o.txt; });
  var replayTicks = canvasOps.filter(function(o) { return o.op === "fillText" && o.y === 155; }).map(function(o) { return o.txt; });

  // 2. Replay with <2 samples <= TM.t -> empty replay state, no stroke
  TM.t = replayT - 1000;
  canvasOps = [];
  drawDW();
  var emptyStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#FF4F00"; });
  var emptyTexts = canvasOps.filter(function(o) { return o.op === "fillText"; }).map(function(o) { return o.txt; });

  // 3. Live mode plots all 5 points and anchors readout to NOW
  TM.on = false;
  TM.t = 0;
  canvasOps = [];
  drawDW();
  var liveStroke = canvasOps.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#FF4F00"; });
  var liveReadout = canvasOps.filter(function(o) { return o.op === "fillText" && o.fillStyle === "#00FFCC"; }).map(function(o) { return o.txt; });

  console.log(JSON.stringify({
    replayPts: replayStroke.length ? replayStroke[0].path.length : 0,
    replayReadout: replayReadout,
    replayTicks: replayTicks,
    emptyStrokeCount: emptyStroke.length,
    emptyTexts: emptyTexts,
    livePts: liveStroke.length ? liveStroke[0].path.length : 0,
    liveReadout: liveReadout
  }));
})();
"""
            res = _run_node(script)
            self.assertEqual(res["replayPts"], 3, f"include_tschart={include_tschart}")
            self.assertEqual(res["replayReadout"], ["-64 dBm 30s ago"], f"include_tschart={include_tschart}")
            self.assertIn("NOW", res["replayTicks"], f"include_tschart={include_tschart}")
            self.assertFalse(any("2h" in t for t in res["replayTicks"]), f"include_tschart={include_tschart}")
            self.assertEqual(res["emptyStrokeCount"], 0, f"include_tschart={include_tschart}")
            self.assertIn("NO REPLAY HISTORY", res["emptyTexts"], f"include_tschart={include_tschart}")
            self.assertEqual(res["livePts"], 5, f"include_tschart={include_tschart}")
            self.assertEqual(res["liveReadout"], ["-31 dBm 5s ago"], f"include_tschart={include_tschart}")

    def test_drawer_syncs_on_tmSet_tmLive_tmClose_and_skips_fm_during_replay(self):
        script = self._build_drawer_replay_harness(include_tschart=True) + r"""
(function() {
  var nowS = NOW / 1000;
  var payload = {
    key: "w:aa:bb:cc:01",
    facts: { ssid: "SYNC-AP", bssid: "aa:bb:cc:01", mhz: 2437, chan: 6, rssi: -45, first: nowS - 10800, last: nowS - 10 },
    active_days_7d: 4,
    note: "initial",
    watch: false,
    hist: [
      [nowS - 7500, -80],
      [nowS - 7260, -72],
      [nowS - 3660, -60],
      [nowS - 10, -45]
    ]
  };
  function countContactFetches() {
    return fetchLog.filter(function(u) { return u.indexOf("/api/contact?") === 0; }).length;
  }

  // Open drawer in live mode
  openDrawer("w:aa:bb:cc:01");
  popFetch("/api/contact?").resolve({ ok: true, status: 200, json: function() { return Promise.resolve(payload); } });
  flushMicrotasks().then(function() {
    var openFetches = countContactFetches();
    // Simulate operator typing an unsaved note
    $("dwN").value = "unsaved operator note";
    DW_NOTE_DIRTY = true;

    // 1. Scrub to -120m and step playback to -122m: updates drawer from cache without fetching /api/contact
    tmSet(120);
    var htmlAt120 = $("dwB").innerHTML;
    tmSet(122, true);
    var htmlAt122 = $("dwB").innerHTML;
    var fetchesDuringReplay = countContactFetches();
    var notePreserved = $("dwN").value === "unsaved operator note" && DW_NOTE_DIRTY === true;

    // 2. fm() while TM.on is true must NOT trigger openDrawer refresh
    fm();
    var metaReq = popFetch("/api/meta");
    metaReq.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 2 }); } });
    return flushMicrotasks().then(function() {
      var fetchesAfterFmReplay = countContactFetches();

      // 3. tmLive() returns to live -> refreshes open drawer once
      tmLive();
      var fetchesAfterTmLive = countContactFetches();
      var liveRefreshReq = popFetch("/api/contact?");
      if (liveRefreshReq) liveRefreshReq.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(payload); } });
      return flushMicrotasks().then(function() {
        // Calling tmLive() again while already live must NOT trigger another fetch
        tmLive();
        var fetchesAfterSecondTmLive = countContactFetches();

        // 4. Re-enter replay, then return to live via tmSet(0) -> refreshes once
        tmSet(60);
        var htmlAt60 = $("dwB").innerHTML;
        tmSet(0);
        var fetchesAfterTmSetZero = countContactFetches();
        var zeroRefreshReq = popFetch("/api/contact?");
        if (zeroRefreshReq) zeroRefreshReq.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(payload); } });
        return flushMicrotasks().then(function() {
          // 5. Re-enter replay, then exit via tmClose(false) -> refreshes once
          tmSet(60);
          tmClose(false);
          var fetchesAfterTmClose = countContactFetches();
          var closeRefreshReq = popFetch("/api/contact?");
          if (closeRefreshReq) closeRefreshReq.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(payload); } });
          return flushMicrotasks().then(function() {
            // 6. fm() while live DOES refresh open drawer
            fm();
            var liveMetaReq = popFetch("/api/meta");
            liveMetaReq.resolve({ ok: true, status: 200, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 2 }); } });
            return flushMicrotasks().then(function() {
              var fetchesAfterFmLive = countContactFetches();
              console.log(JSON.stringify({
                openFetches: openFetches,
                htmlAt120: htmlAt120,
                htmlAt122: htmlAt122,
                htmlAt60: htmlAt60,
                fetchesDuringReplay: fetchesDuringReplay,
                notePreserved: notePreserved,
                fetchesAfterFmReplay: fetchesAfterFmReplay,
                fetchesAfterTmLive: fetchesAfterTmLive,
                fetchesAfterSecondTmLive: fetchesAfterSecondTmLive,
                fetchesAfterTmSetZero: fetchesAfterTmSetZero,
                fetchesAfterTmClose: fetchesAfterTmClose,
                fetchesAfterFmLive: fetchesAfterFmLive
              }));
            });
          });
        });
      });
    });
  });
})();
"""
        res = _run_node(script)
        self.assertEqual(res["openFetches"], 1)
        self.assertIn("-72 dBm", res["htmlAt120"])
        self.assertIn("-80 dBm", res["htmlAt122"])
        self.assertIn("-60 dBm", res["htmlAt60"])
        self.assertEqual(res["fetchesDuringReplay"], 1)
        self.assertTrue(res["notePreserved"])
        self.assertEqual(res["fetchesAfterFmReplay"], 1)
        self.assertEqual(res["fetchesAfterTmLive"], 2)
        self.assertEqual(res["fetchesAfterSecondTmLive"], 2)
        self.assertEqual(res["fetchesAfterTmSetZero"], 3)
        self.assertEqual(res["fetchesAfterTmClose"], 4)
        self.assertEqual(res["fetchesAfterFmLive"], 5)

    def test_live_alerts_and_status_pill_decoupled_from_tm_replay(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        render_block = _extract_js_block(html, "function renderHud(){", "function shortSt(")
        rtone_block = _extract_js_block(html, "var RTONE={", "function sfx(kind){")
        alert_sound_block = _extract_js_block(html, "function alertSound(alerts){", "function openDrawer(")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var t0 = 0;
var VIEW = "hud";
var DIRTY = {{ hud: true, wifi: true, lte: true, alr: true, fx: true }};
var IS_CACHED = false, CACHE_TS = 0, lastMsg = FIXED_NOW_MS;
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}}, OCC = {{}}, PRES = 0, INS = null, WATCH = {{}};
var ALKNOWN = {{}}, SND = true;
var document = {{ hidden: false }};
var pulseCalls = [], chirpCalls = [], sfxCalls = [], lastPTiles = null;
var window = {{
  _opPulse: function(v) {{ pulseCalls.push(v); }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{ id: id, style: {{}}, textContent: "", value: 0, className: "", setAttribute: function() {{}} }};
  }}
  return domNodes[id];
}}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
function shortSt(x) {{ return String(x || "-"); }}
function updateHudRibbon() {{}}
function renderFoot() {{}}
function reconcileCb() {{}}
function occStrip() {{}}
function reconcileAlrBox() {{}}
function updateHudPTiles(pv) {{ lastPTiles = pv; }}
function spark() {{}}
function timeline() {{}}
function updateHudScope() {{}}
function chirp(n, f, dur) {{ chirpCalls.push([n, f, dur]); }}
function sfx(kind) {{ sfxCalls.push(kind); }}
function renderActiveView() {{ if (VIEW === "hud" && DIRTY.hud) {{ DIRTY.hud = false; renderHud(); }} }}
{ago_block}
{norm_block}
{tm_block}
{render_block}
{rtone_block}
{alert_sound_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 6 * 3600; // -6h

  // 1. Live alert arrives during -6h replay (with a sparse null entry in allAlerts)
  M = {{
    state: {{ lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 10240, lte_cells: [] }},
    wifi: [],
    watchdog: {{
      alerts: [
        null,
        {{ ts: new Date((nowS - 10) * 1000).toISOString(), rule: "EVIL_TWIN", sev: "HIGH" }},
        {{ ts: new Date((nowS - 5) * 1000).toISOString(), rule: "CUSTOM_INFO", sev: "INFO" }}
      ]
    }},
    phy: {{ last_rssi: -70, vals: [-70] }},
    ring: []
  }};
  TM_HISTS = {{}};
  TM.on = true;
  TM.t = replayT;
  TM.deep = true;
  render();

  var liveDuringReplay = {{
    sub: $("sub").textContent,
    light: $("light").className,
    chirpCalls: chirpCalls.slice(),
    sfxCalls: sfxCalls.slice(),
    pulseCalls: pulseCalls.slice(),
    alertsTile: lastPTiles[4]
  }};

  // Returning to LIVE after 160s must NOT re-fire already-sounded live alerts
  FIXED_NOW_MS += 160000;
  lastMsg = FIXED_NOW_MS;
  tmLive();
  var afterTmLive = {{
    chirpCount: chirpCalls.length,
    sfxCount: sfxCalls.length,
    pulseCount: pulseCalls.length,
    sub: $("sub").textContent,
    light: $("light").className
  }};

  // 2. 6-hour-old historical alert during -6h replay must NOT set #sub to ALERT ACTIVE
  //    or fire audio/pulse, while replay HUD ALERTS KPI tile remains "hot"
  FIXED_NOW_MS = 1766000000000;
  lastMsg = FIXED_NOW_MS;
  nowS = FIXED_NOW_MS / 1000;
  replayT = nowS - 6 * 3600;
  ALKNOWN = {{}};
  chirpCalls = []; sfxCalls = []; pulseCalls = [];
  M = {{
    state: {{ lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 10240, lte_cells: [] }},
    wifi: [],
    watchdog: {{
      alerts: [
        {{ ts: new Date((replayT - 60) * 1000).toISOString(), rule: "EVIL_TWIN", sev: "HIGH" }}
      ]
    }},
    phy: {{ last_rssi: -70, vals: [-70] }},
    ring: []
  }};
  TM.on = true;
  TM.t = replayT;
  render();
  var oldReplayAlert = {{
    sub: $("sub").textContent,
    light: $("light").className,
    chirpCount: chirpCalls.length,
    sfxCount: sfxCalls.length,
    pulseCount: pulseCalls.length,
    alertsTile: lastPTiles[4]
  }};

  // 3. #sub reflects live allCons.length ("CONTACTS LIVE") even when replay cons.length is 0
  M = {{
    state: {{ lte: "LIVE", wifi: "SCANNING", lte_diag_bytes: 10240, lte_cells: [] }},
    wifi: [
      {{ bssid: "aa:bb:cc:00:00:99", ssid: "LIVE_AP", mhz: 2437, chan: 6, rssi: -55, first: nowS - 120, last: nowS - 5 }}
    ],
    watchdog: {{ alerts: [] }},
    phy: {{ last_rssi: -70, vals: [-70] }},
    ring: []
  }};
  TM.on = true;
  TM.t = replayT;
  render();
  var liveConsDuringEmptyReplay = {{
    sub: $("sub").textContent,
    light: $("light").className,
    emittersTile: lastPTiles[3]
  }};

  // 4. LINK DOWN (staleSec > 20) and IS_CACHED keep priority over liveFreshAl > 0
  M.watchdog.alerts = [{{ ts: new Date((nowS - 10) * 1000).toISOString(), rule: "EVIL_TWIN", sev: "HIGH" }}];
  lastMsg = FIXED_NOW_MS - 30000;
  render();
  var linkDownPriority = {{ sub: $("sub").textContent, light: $("light").className }};

  IS_CACHED = true;
  CACHE_TS = FIXED_NOW_MS - 5000;
  render();
  var cachedPriority = {{ sub: $("sub").textContent, light: $("light").className }};

  console.log(JSON.stringify({{
    liveDuringReplay: liveDuringReplay,
    afterTmLive: afterTmLive,
    oldReplayAlert: oldReplayAlert,
    liveConsDuringEmptyReplay: liveConsDuringEmptyReplay,
    linkDownPriority: linkDownPriority,
    cachedPriority: cachedPriority
  }}));
}})();
"""
        res = _run_node(script)

        # 1. Live alert fires audio, _opPulse(1.0), and ALERT ACTIVE during replay
        ldr = res["liveDuringReplay"]
        self.assertTrue(ldr["sub"].startswith("ALERT ACTIVE"))
        self.assertEqual(ldr["light"], "alert")
        self.assertEqual(ldr["chirpCalls"], [[3, 1180, 0.13]])
        self.assertEqual(ldr["sfxCalls"], ["alert"])
        self.assertEqual(ldr["pulseCalls"], [1.0, 1.0])
        self.assertEqual(ldr["alertsTile"], ["ALERTS", 0, ""])

        # Does not re-fire on tmLive()
        atl = res["afterTmLive"]
        self.assertEqual(atl["chirpCount"], 1)
        self.assertEqual(atl["sfxCount"], 1)
        self.assertEqual(atl["pulseCount"], 2)
        self.assertTrue(atl["sub"].startswith("ALERT ACTIVE"))
        self.assertEqual(atl["light"], "alert")

        # 2. 6h-old replay alert does not trigger ALERT ACTIVE or sound, but replay HUD tile is hot
        ora = res["oldReplayAlert"]
        self.assertTrue(ora["sub"].startswith("MONITORING"))
        self.assertEqual(ora["light"], "")
        self.assertEqual(ora["chirpCount"], 0)
        self.assertEqual(ora["sfxCount"], 0)
        self.assertEqual(ora["pulseCount"], 0)
        self.assertEqual(ora["alertsTile"], ["ALERTS", 1, "hot"])

        # 3. #sub reflects allCons.length ("CONTACTS LIVE") even when replay cons.length is 0
        lc = res["liveConsDuringEmptyReplay"]
        self.assertTrue(lc["sub"].startswith("CONTACTS LIVE"))
        self.assertEqual(lc["light"], "")
        self.assertEqual(lc["emittersTile"], ["EMITTERS", 0, ""])

        # 4. LINK DOWN and IS_CACHED keep priority over liveFreshAl > 0
        self.assertTrue(res["linkDownPriority"]["sub"].startswith("LINK DOWN"))
        self.assertEqual(res["linkDownPriority"]["light"], "alert")
        self.assertTrue(res["cachedPriority"]["sub"].startswith("CACHED "))
        self.assertEqual(res["cachedPriority"]["light"], "")

    def test_sync_live_link_chrome_staleness_boundary_and_heartbeat_recovery(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        render_block = _extract_js_block(html, "function renderHud(){", "function shortSt(")
        rtone_block = _extract_js_block(html, "var RTONE={", "function sfx(kind){")
        alert_sound_block = _extract_js_block(html, "function alertSound(alerts){", "function openDrawer(")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var t0 = 0;
var VIEW = "hud";
var DIRTY = {{ hud: true, wifi: true, lte: true, alr: true, fx: true }};
var IS_CACHED = false, CACHE_TS = 0, lastMsg = FIXED_NOW_MS, ws = {{ readyState: 1 }};
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}}, OCC = {{}}, PRES = 0, INS = null, WATCH = {{}};
var ALKNOWN = {{}}, SND = true;
var document = {{ hidden: false }};
var lastRibbon = null, ribbonCalls = 0, chirpCalls = 0, renderHudCalls = 0;
var window = {{ _opPulse: function() {{}} }};
var domNodes = {{}};
var allowNullChrome = false;
function $(id) {{
  if (allowNullChrome && (id === "light" || id === "sub")) return null;
  if (!domNodes[id]) {{
    domNodes[id] = {{ id: id, style: {{}}, textContent: "", value: 0, className: "", setAttribute: function() {{}} }};
  }}
  return domNodes[id];
}}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
function shortSt(x) {{ return String(x || "-"); }}
function updateHudRibbon(items) {{ ribbonCalls++; lastRibbon = items; }}
function renderFoot() {{}}
function reconcileCb() {{}}
function occStrip() {{}}
function reconcileAlrBox() {{}}
function updateHudPTiles() {{}}
function spark() {{}}
function timeline() {{}}
function updateHudScope() {{}}
function chirp() {{ chirpCalls++; }}
function sfx() {{}}
function renderActiveView() {{ if (VIEW === "hud" && DIRTY.hud) {{ DIRTY.hud = false; renderHudCalls++; renderHud(); }} }}
{ago_block}
{norm_block}
{tm_block}
{render_block}
{rtone_block}
{alert_sound_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  function linkTile() {{
    if (!lastRibbon) return null;
    for (var i = 0; i < lastRibbon.length; i++) {{
      if (lastRibbon[i][0] === "LINK") return lastRibbon[i];
    }}
    return null;
  }}

  M = {{
    state: {{ lte: "LIVE", wifi: "SCANNING", wifi_networks: 1, lte_diag_bytes: 2048, lte_cells: [] }},
    wifi: [{{ bssid: "aa:bb:cc:00:00:01", ssid: "LAB_AP", mhz: 2437, chan: 6, rssi: -52, first: nowS - 60, last: nowS - 2 }}],
    watchdog: {{ alerts: [] }},
    phy: {{ last_rssi: -68, vals: [-68] }},
    ring: [],
    ha_ts: nowS - 5
  }};

  // 1. Unified 20s staleness boundary: staleSec === 20 is LIVE across #sub, #light, and ribbon LINK tile
  lastMsg = FIXED_NOW_MS - 20000;
  render();
  var at20s = {{ sub: $("sub").textContent, light: $("light").className, link: linkTile() }};

  // 2. staleSec === 25 is DOWN across #sub, #light, and ribbon LINK tile
  lastMsg = FIXED_NOW_MS - 25000;
  render();
  var at25s = {{ sub: $("sub").textContent, light: $("light").className, link: linkTile() }};

  // 3. Heartbeat recovery via syncLiveLinkChrome() clears LINK DOWN without hist/DIRTY/renderHud side effects
  DIRTY.hud = DIRTY.wifi = DIRTY.lte = DIRTY.alr = DIRTY.fx = false;
  var histBefore = hist.length;
  var renderHudBefore = renderHudCalls;
  var chirpBefore = chirpCalls;
  lastMsg = FIXED_NOW_MS;
  syncLiveLinkChrome();
  var afterRecoverContacts = {{
    sub: $("sub").textContent,
    light: $("light").className,
    link: linkTile(),
    histDelta: hist.length - histBefore,
    dirtyAny: !!(DIRTY.hud || DIRTY.wifi || DIRTY.lte || DIRTY.alr || DIRTY.fx),
    renderHudDelta: renderHudCalls - renderHudBefore,
    chirpDelta: chirpCalls - chirpBefore
  }};

  // 4. Recovery with active live alert sets ALERT ACTIVE + alert light + WS LIVE
  M.watchdog.alerts = [{{ ts: new Date((nowS - 10) * 1000).toISOString(), rule: "EVIL_TWIN", sev: "HIGH" }}];
  syncLiveLinkChrome();
  var afterRecoverAlert = {{ sub: $("sub").textContent, light: $("light").className, link: linkTile() }};

  // 5. Recovery with no alerts and no contacts sets MONITORING + clear light + WS LIVE
  M.watchdog.alerts = [];
  M.wifi = [];
  syncLiveLinkChrome();
  var afterRecoverQuiet = {{ sub: $("sub").textContent, light: $("light").className, link: linkTile() }};

  // 6. IS_CACHED keeps CACHED ... SYNC and WS DOWN even if lastMsg is recent
  IS_CACHED = true;
  CACHE_TS = FIXED_NOW_MS - 12000;
  lastMsg = FIXED_NOW_MS;
  syncLiveLinkChrome();
  var whileCached = {{
    sub: $("sub").textContent,
    light: $("light").className,
    link: linkTile(),
    isCached: IS_CACHED
  }};
  IS_CACHED = false;

  // 7. Guards: document.hidden, !M, and null #light/#sub do not throw or mutate
  var ribbonBeforeGuards = ribbonCalls;
  document.hidden = true;
  syncLiveLinkChrome();
  var afterHidden = ribbonCalls - ribbonBeforeGuards;
  document.hidden = false;

  var savedM = M;
  M = null;
  syncLiveLinkChrome();
  var afterNullM = ribbonCalls - ribbonBeforeGuards;
  M = savedM;

  allowNullChrome = true;
  syncLiveLinkChrome();
  var afterNullDom = ribbonCalls - ribbonBeforeGuards;
  allowNullChrome = false;

  console.log(JSON.stringify({{
    at20s: at20s,
    at25s: at25s,
    afterRecoverContacts: afterRecoverContacts,
    afterRecoverAlert: afterRecoverAlert,
    afterRecoverQuiet: afterRecoverQuiet,
    whileCached: whileCached,
    afterHidden: afterHidden,
    afterNullM: afterNullM,
    afterNullDom: afterNullDom
  }}));
}})();
"""
        res = _run_node(script)

        self.assertTrue(res["at20s"]["sub"].startswith("CONTACTS LIVE"))
        self.assertEqual(res["at20s"]["light"], "")
        self.assertEqual(res["at20s"]["link"][1], "WS LIVE")

        self.assertTrue(res["at25s"]["sub"].startswith("LINK DOWN"))
        self.assertEqual(res["at25s"]["light"], "alert")
        self.assertEqual(res["at25s"]["link"][1], "WS DOWN")

        rec = res["afterRecoverContacts"]
        self.assertTrue(rec["sub"].startswith("CONTACTS LIVE"))
        self.assertEqual(rec["light"], "")
        self.assertEqual(rec["link"][1], "WS LIVE")
        self.assertEqual(rec["histDelta"], 0)
        self.assertFalse(rec["dirtyAny"])
        self.assertEqual(rec["renderHudDelta"], 0)
        self.assertEqual(rec["chirpDelta"], 0)

        self.assertTrue(res["afterRecoverAlert"]["sub"].startswith("ALERT ACTIVE"))
        self.assertEqual(res["afterRecoverAlert"]["light"], "alert")
        self.assertEqual(res["afterRecoverAlert"]["link"][1], "WS LIVE")

        self.assertTrue(res["afterRecoverQuiet"]["sub"].startswith("MONITORING"))
        self.assertEqual(res["afterRecoverQuiet"]["light"], "")
        self.assertEqual(res["afterRecoverQuiet"]["link"][1], "WS LIVE")

        self.assertTrue(res["whileCached"]["sub"].startswith("CACHED "))
        self.assertIn("SYNC", res["whileCached"]["sub"])
        self.assertEqual(res["whileCached"]["light"], "")
        self.assertEqual(res["whileCached"]["link"][1], "WS DOWN")
        self.assertTrue(res["whileCached"]["isCached"])

        self.assertEqual(res["afterHidden"], 0)
        self.assertEqual(res["afterNullM"], 0)
        self.assertEqual(res["afterNullDom"], 1)

    def test_render_wifi_replay_projection_and_live_mode(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        st_block = _extract_js_block(html, "function shortSt(", "function spark(){")
        wifi_block = _extract_js_block(html, "function renderWifi(){", "function renderLte(){")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var VIEW = "wifi";
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}};
function esc(s) {{ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}
var headerNode = {{ textContent: "" }};
var document = {{
  querySelector: function(sel) {{ return sel === "#v-wifi > .h2 .r" ? headerNode : null; }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{ id: id, style: {{}}, textContent: "", innerHTML: "", value: 0, setAttribute: function() {{}} }};
  }}
  return domNodes[id];
}}
{ago_block}
{norm_block}
{tm_block}
{st_block}
{wifi_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 7200; // -2h

  M = {{
    state: {{ wifi_src: "wpa_ctrl", ble: "STANDBY", gnss: "STANDBY", rtl_sdr: "STANDBY" }},
    wifi: [
      {{ bssid: "aa:bb:cc:00:00:01", ssid: "CORP_5G", mhz: 5180, chan: 36, rssi: -48, cipher: "WPA2", first: replayT - 600, last: nowS - 5 }},
      {{ bssid: "aa:bb:cc:00:00:02", ssid: "FUTURE_ONLY", mhz: 2437, chan: 6, rssi: -52, cipher: "WPA3", first: replayT + 1800, last: nowS - 10 }}
    ]
  }};
  TM_HISTS = {{
    "w:aa:bb:cc:00:00:01": [[replayT - 30, -71], [nowS - 5, -48]],
    "w:aa:bb:cc:00:00:02": [[replayT + 1800, -52]]
  }};

  // 1. Replay mode with 1 projected BSS
  TM.on = true;
  TM.t = replayT;
  _renderCons = tmCons(normContacts());
  renderWifi();
  var replayState = {{
    header: headerNode.textContent,
    sensorCards: $("sensorCards").innerHTML,
    rows: $("wifiRows").innerHTML
  }};

  // 2. Replay mode with empty projected contacts
  _renderCons = [];
  renderWifi();
  var emptyReplayState = {{
    header: headerNode.textContent,
    rows: $("wifiRows").innerHTML
  }};

  // 3. Live mode
  TM.on = false;
  TM.t = 0;
  _renderCons = normContacts();
  renderWifi();
  var liveState = {{
    header: headerNode.textContent,
    sensorCards: $("sensorCards").innerHTML,
    rows: $("wifiRows").innerHTML
  }};

  console.log(JSON.stringify({{
    replayState: replayState,
    emptyReplayState: emptyReplayState,
    liveState: liveState
  }}));
}})();
"""
        res = _run_node(script)
        rp = res["replayState"]
        self.assertIn("1 BSS observed", rp["header"])
        self.assertIn("REPLAY", rp["header"])
        self.assertIn("live-only", rp["sensorCards"])
        self.assertIn("aa:bb:cc:00:00:01", rp["rows"])
        self.assertIn("CORP_5G", rp["rows"])
        self.assertIn("5.18 GHz ch36", rp["rows"])
        self.assertIn("-71 dBm", rp["rows"])
        self.assertIn("WPA2", rp["rows"])
        self.assertNotIn("-48 dBm", rp["rows"])
        self.assertNotIn("FUTURE_ONLY", rp["rows"])
        # Ages anchored to TM.t: first = replayT - 600 -> 10m, last = replayT - 30 -> 30s
        self.assertIn('<div class="ro">10m</div>', rp["rows"])
        self.assertIn('<div class="rc">30s</div>', rp["rows"])

        er = res["emptyReplayState"]
        self.assertIn("0 BSS observed", er["header"])
        self.assertIn("NO REPLAY BSS OBSERVED", er["rows"])

        lv = res["liveState"]
        self.assertEqual(lv["header"], "wpa_ctrl - 2 BSS observed")
        self.assertNotIn("live-only", lv["sensorCards"])
        self.assertIn("CORP_5G", lv["rows"])
        self.assertIn("FUTURE_ONLY", lv["rows"])
        self.assertIn("-48 dBm", lv["rows"])
        self.assertIn('<div class="rc">5s</div>', lv["rows"])

    def test_render_lte_replay_projection_masking_and_phybig(self):
        html = _read_index_html()
        ts_block = _extract_js_block(html, "var TSChart=(function(){", "function fit(){}")
        norm_block = _extract_js_block(html, "function bandOf(", "var TM_HISTS=null;")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        lte_block = _extract_js_block(html, "function renderLte(){", "function renderAlerts(){")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var VIEW = "lte";
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}};
function esc(s) {{ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}
var phyOps = [];
var phyCtx = {{
  fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", _path: [],
  fillRect: function(x,y,w,h) {{ phyOps.push({{op:"fillRect", fillStyle:this.fillStyle, x:x, y:y, w:w, h:h}}); }},
  fillText: function(t,x,y) {{ phyOps.push({{op:"fillText", fillStyle:this.fillStyle, txt:String(t), x:x, y:y}}); }},
  measureText: function(t) {{ return {{ width: String(t).length * 6 }}; }},
  beginPath: function() {{ this._path = []; }},
  moveTo: function(x,y) {{ this._path.push(["M", x, y]); }},
  lineTo: function(x,y) {{ this._path.push(["L", x, y]); }},
  stroke: function() {{ phyOps.push({{op:"stroke", strokeStyle:this.strokeStyle, lineWidth:this.lineWidth, path:this._path.slice()}}); }}
}};
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{
      id: id, width: 820, height: 230, style: {{}}, textContent: "", innerHTML: "", value: 0,
      setAttribute: function() {{}},
      getContext: function() {{ return phyCtx; }}
    }};
  }}
  return domNodes[id];
}}
{ts_block}
{norm_block}
{tm_block}
{lte_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 7200; // -2h

  M = {{
    state: {{
      lte_cells: [
        {{ pci: 101, earfcn: 5110, rsrp: -72, tac: 42, src: "diag", t: nowS - 5 }},
        {{ pci: 202, earfcn: 5230, rsrp: -81, tac: 99, src: "diag", t: nowS - 3 }}
      ],
      rrc_logs_total: 123,
      mib_obs: 45,
      paging_win: 9,
      lte_diag_bytes: 51200,
      lte_sim: "NO_SIM",
      bridge_clients: 2
    }},
    ring: [{{ name: "diag_001.qmdl", size: 2097152 }}],
    phy: {{ last_rssi: -60, vals: [-60, -61, -62, -63, -64] }}
  }};
  TM_HISTS = {{
    "c:101": [[replayT - 45, -94], [nowS - 5, -72]],
    "c:202": [[replayT + 1800, -81]]
  }};
  HIST = {{
    phy: [
      [replayT - 1800, -96],
      [replayT - 900, -92],
      [replayT - 30, -90],
      [replayT + 1800, -61],
      [nowS - 10, -60]
    ]
  }};

  // 1. Replay mode with >=2 PHY samples <= TM.t
  TM.on = true;
  TM.t = replayT;
  _renderCons = tmCons(normContacts());
  phyOps.length = 0;
  renderLte();
  var replayState = {{
    lteCells: $("lteCells").innerHTML,
    ringCount: $("ringCount").textContent,
    ringList: $("ringList").innerHTML,
    decStats: $("decStats").innerHTML,
    origCellRsrp: M.state.lte_cells[0].rsrp,
    phyStrokes: phyOps.filter(function(o) {{ return o.op === "stroke" && o.strokeStyle === "#0a8a8e"; }}).map(function(o) {{ return o.path.length; }}),
    xLabels: phyOps.filter(function(o) {{ return o.op === "fillText" && o.y >= 220; }}).map(function(o) {{ return o.txt; }})
  }};

  // 2. Replay mode with <2 PHY samples <= TM.t and no replayed cells
  HIST = {{ phy: [[replayT - 30, -90], [replayT + 600, -65]] }};
  _renderCons = [];
  phyOps.length = 0;
  renderLte();
  var noDataReplay = {{
    lteCells: $("lteCells").innerHTML,
    phyStrokes: phyOps.filter(function(o) {{ return o.op === "stroke" && o.strokeStyle === "#0a8a8e"; }}).length,
    noDataTexts: phyOps.filter(function(o) {{ return o.op === "fillText" && o.txt.indexOf("NO REPLAY PHY DATA") >= 0; }}).map(function(o) {{ return o.txt; }})
  }};

  // 3. Live mode restores live cells, ring, decStats, and M.phy.vals (LIVE)
  TM.on = false;
  TM.t = 0;
  _renderCons = normContacts();
  phyOps.length = 0;
  renderLte();
  var liveState = {{
    lteCells: $("lteCells").innerHTML,
    ringCount: $("ringCount").textContent,
    ringList: $("ringList").innerHTML,
    decStats: $("decStats").innerHTML,
    xLabels: phyOps.filter(function(o) {{ return o.op === "fillText" && o.y >= 220; }}).map(function(o) {{ return o.txt; }})
  }};

  console.log(JSON.stringify({{
    replayState: replayState,
    noDataReplay: noDataReplay,
    liveState: liveState
  }}));
}})();
"""
        res = _run_node(script)
        rp = res["replayState"]
        self.assertIn("PCI 101", rp["lteCells"])
        self.assertIn("-94 dBm", rp["lteCells"])
        self.assertNotIn("-72 dBm", rp["lteCells"])
        self.assertNotIn("PCI 202", rp["lteCells"])
        # Must not mutate M.state.lte_cells in place
        self.assertEqual(rp["origCellRsrp"], -72)
        self.assertEqual(rp["ringCount"], "- (live-only)")
        self.assertIn("live-only", rp["ringList"])
        self.assertNotIn("diag_001.qmdl", rp["ringList"])
        self.assertIn("live-only", rp["decStats"])
        self.assertNotIn("123", rp["decStats"])
        self.assertNotIn("50 KB", rp["decStats"])
        # Exactly 3 points <= replayT plotted (future 2 points excluded)
        self.assertEqual(rp["phyStrokes"], [3])
        # Ticks anchored to TM.t (not live M.phy.vals RECENT ... LIVE, and right edge near NOW)
        self.assertTrue(any(t == "NOW" for t in rp["xLabels"]))
        self.assertFalse(any("LIVE" in t for t in rp["xLabels"]))

        nd = res["noDataReplay"]
        self.assertIn("NO REPLAY CELLS", nd["lteCells"])
        self.assertEqual(nd["phyStrokes"], 0)
        self.assertEqual(nd["noDataTexts"], ["NO REPLAY PHY DATA"])

        lv = res["liveState"]
        self.assertIn("PCI 101", lv["lteCells"])
        self.assertIn("-72 dBm", lv["lteCells"])
        self.assertIn("PCI 202", lv["lteCells"])
        self.assertEqual(lv["ringCount"], "1 files")
        self.assertIn("diag_001.qmdl", lv["ringList"])
        self.assertIn("123", lv["decStats"])
        self.assertIn("50 KB", lv["decStats"])
        self.assertNotIn("live-only", lv["decStats"])
        self.assertTrue(any("RECENT 5 SAMPLES (LIVE)" in t for t in lv["xLabels"]))

    def test_render_alerts_replay_filtering_and_ha_live_only(self):
        html = _read_index_html()
        ago_block = _extract_js_block(html, "function fmtDur(", "var TSChart=(function(){")
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY={hud:true")
        alr_block = _extract_js_block(html, "function renderAlerts(){", "function renderFx(){")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var VIEW = "alr";
var HISTS = {{}}, HISTS_REV = 0, HIST = null, hist = [], seen = {{}};
function esc(s) {{ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{ id: id, style: {{}}, textContent: "", innerHTML: "", value: 0, setAttribute: function() {{}} }};
  }}
  return domNodes[id];
}}
{ago_block}
{tm_block}
{alr_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var replayT = nowS - 7200; // -2h

  M = {{
    ha_ts: nowS - 15,
    watchdog: {{
      rules_active: ["EVIL_TWIN", "IMSI_CATCHER"],
      alerts: [
        {{ ts: new Date((replayT - 300) * 1000).toISOString(), rule: "PAST_RULE", sev: "HIGH", data: "before tm" }},
        {{ ts: new Date((replayT + 600) * 1000).toISOString(), rule: "FUTURE_RULE", sev: "HIGH", data: "after tm" }}
      ]
    }}
  }};

  // 1. Replay mode filters out FUTURE_RULE and masks #haBox as live-only
  TM.on = true;
  TM.t = replayT;
  renderAlerts();
  var replayState = {{
    haBox: $("haBox").innerHTML,
    alertRows: $("alertRows").innerHTML
  }};

  // 2. Replay mode before any alerts shows NO REPLAY ALERTS
  TM.t = replayT - 3600;
  renderAlerts();
  var emptyReplayRows = $("alertRows").innerHTML;

  // 3. Live mode shows both alerts and live HA push age
  TM.on = false;
  TM.t = 0;
  renderAlerts();
  var liveState = {{
    haBox: $("haBox").innerHTML,
    alertRows: $("alertRows").innerHTML
  }};

  console.log(JSON.stringify({{
    replayState: replayState,
    emptyReplayRows: emptyReplayRows,
    liveState: liveState
  }}));
}})();
"""
        res = _run_node(script)
        rp = res["replayState"]
        self.assertIn("live-only", rp["haBox"])
        self.assertNotIn("15s ago", rp["haBox"])
        self.assertIn("PAST_RULE", rp["alertRows"])
        self.assertNotIn("FUTURE_RULE", rp["alertRows"])

        self.assertIn("NO REPLAY ALERTS", res["emptyReplayRows"])

        lv = res["liveState"]
        self.assertNotIn("live-only", lv["haBox"])
        self.assertIn("15s ago", lv["haBox"])
        self.assertIn("PAST_RULE", lv["alertRows"])
        self.assertIn("FUTURE_RULE", lv["alertRows"])


if __name__ == "__main__":
    unittest.main()
