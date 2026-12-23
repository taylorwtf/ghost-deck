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
        tm_block, spark_block, timeline_block, _ = _extract_tm_and_timeline_snippets()
        combined = tm_block + "\n" + spark_block + "\n" + timeline_block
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
        ]
        for pat, desc in forbidden_patterns:
            self.assertIsNone(
                re.search(pat, combined),
                f"Found non-ES5 syntax ({desc}) in Time Machine / timeline code",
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
    { key: "W:old:2", first: nowS - 172800, last: nowS - 90000 },
    { key: "W:null", first: null },
    { key: "W:nan", first: NaN, last: NaN },
    { key: "W:missing" },
    { key: "W:persist:now", first: nowS - 172800, last: nowS - 30 },
    { key: "W:in:6h", first: nowS - 21600 },
    { key: "W:fallback:seen", first: NaN, last: null },
    { key: "W:in:1h", first: nowS - 3600, last: Infinity }
  ];
  seen = {
    "W:old:1": nowS - 90000,
    "W:old:2": nowS - 172800,
    "W:null": null,
    "W:nan": NaN,
    "W:persist:now": nowS - 172800,
    "W:in:6h": nowS - 21600,
    "W:fallback:seen": nowS - 7200,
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
    expectedXs: [
      expectedPx(nowS - 30) - 1,
      expectedPx(nowS - 21600) - 1,
      expectedPx(nowS - 7200) - 1,
      expectedPx(nowS - 3600) - 1
    ],
    clampedAt56Count: clampedAt56.length,
    seenPersistUnchanged: seen["W:persist:now"] === nowS - 172800
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["count"], 4)
        self.assertEqual(res["clampedAt56Count"], 0)
        self.assertTrue(res["seenPersistUnchanged"])
        for got, exp in zip(res["xs"], res["expectedXs"]):
            self.assertAlmostEqual(got, exp, places=2)

    def test_timeline_cellcounts_filters_stale_invalid_and_clamps_boundary_buckets(self):
        script = _build_harness_prefix() + """
(function() {
  var W = 1818;
  // Set NOW to :45 past an hour so a 24h-boundary bucket has hb + 1800 < tw
  var hourBase = Math.floor((FIXED_NOW_MS / 1000) / 3600) * 3600;
  var nowS = hourBase + 2700;
  NOW = nowS * 1000;
  var tw = nowS - 86400;
  function expectedPx(ts) {
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }

  var staleHb = Math.floor(tw / 3600) * 3600 - 3600;     // ends before tw
  var exactStaleHb = tw - 3600;                          // hb + 3600 === tw
  var boundaryHb = Math.floor(tw / 3600) * 3600;         // hb < tw < hb + 3600 (15m visible)
  var interiorHb = hourBase - 6 * 3600;                  // fully inside [tw, nowS]
  var currentHb = hourBase;                              // hb < nowS < hb + 3600 (45m visible)
  var futureHb = hourBase + 3600;                        // >= nowS

  HIST = {
    cellcounts: [
      null,
      [NaN, 3],
      [interiorHb, NaN],
      [interiorHb, 0],
      [interiorHb, -2],
      [staleHb, 5],
      [exactStaleHb, 4],
      [boundaryHb, 3],
      [interiorHb, 2],
      [currentHb, 4],
      [futureHb, 2]
    ]
  };
  TM.on = false;
  canvasOps = [];
  timeline([], []);

  var cellRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#009ca6" && o.y === 34 && o.w === 5;
  });
  var atOrLeftOf56 = cellRects.filter(function(o) { return o.x <= 56; });

  var expBoundaryMid = (tw + (boundaryHb + 3600)) * 0.5;
  var expInteriorMid = interiorHb + 1800;
  var expCurrentMid = (currentHb + nowS) * 0.5;

  console.log(JSON.stringify({
    count: cellRects.length,
    atOrLeftOf56: atOrLeftOf56.length,
    xs: cellRects.map(function(o) { return o.x; }),
    expectedXs: [
      expectedPx(expBoundaryMid) - 2,
      expectedPx(expInteriorMid) - 2,
      expectedPx(expCurrentMid) - 2
    ]
  }));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["atOrLeftOf56"], 0)
        for got, exp in zip(res["xs"], res["expectedXs"]):
            self.assertAlmostEqual(got, exp, places=2)

    def test_timeline_retains_full_24h_contacts_during_tm_replay(self):
        html = _read_index_html()
        render_hud_block = _extract_js_block(html, "function renderHud(){", "function render(){")
        render_block = _extract_js_block(html, "function render(){", "function shortSt(")
        norm_block = _extract_js_block(html, "function normContacts(){", "var TM_HISTS=null;")
        self.assertIn("timeline(allCons,alerts)", render_hud_block)
        self.assertIn("_renderAllCons=allCons;", render_block)

        script = _build_harness_prefix() + f"""
var window = {{}};
var _renderCons = null, _renderAllCons = null, _renderAlerts = [], _renderFreshAl = 0;
var DIRTY = {{ hud: false, wifi: false, lte: false, alr: false, fx: false }};
var t0 = 0, lastMsg = FIXED_NOW_MS, IS_CACHED = false, CACHE_TS = 0;
function bandOf() {{ return "B2"; }}
function bandFreq() {{ return {{ dl: "1950.0", ul: "1905.0" }}; }}
function shortSt(s) {{ return String(s || ""); }}
function ago() {{ return "1m"; }}
function updateHudRibbon() {{}}
function alertSound() {{}}
function reconcileCb() {{}}
function occStrip() {{}}
function reconcileAlrBox() {{}}
function updateHudPTiles() {{}}
function updateHudScope() {{}}
function renderFoot() {{}}
function renderActiveView() {{}}
{norm_block}
{render_hud_block}
{render_block}
(function() {{
  var nowS = FIXED_NOW_MS / 1000;
  var W = 1818;
  var tw = nowS - 86400;
  function expectedPx(ts) {{
    return Math.max(56, Math.min(W - 24, (ts - tw) / 86400 * (W - 80) + 56));
  }}

  M = {{
    state: {{ lte: "ok", wifi: "ok", lte_cells: [] }},
    watchdog: {{ alerts: [] }},
    wifi: [
      {{ bssid: "aa:bb:cc:01", ssid: "At12h", mhz: 2437, chan: 6, rssi: -60, first: nowS - 50000, last: nowS - 43200 }},
      {{ bssid: "aa:bb:cc:02", ssid: "At2h", mhz: 5180, chan: 36, rssi: -52, first: nowS - 172800, last: nowS - 7200 }}
    ]
  }};
  TM_HISTS = {{
    "w:aa:bb:cc:01": [[nowS - 43200, -61]],
    "w:aa:bb:cc:02": [[nowS - 7200, -53]]
  }};
  TM.on = true;
  TM.t = nowS - 12 * 3600;
  TM.deep = true;
  seen = {{}};

  render();
  canvasOps = [];
  renderHud();

  var contactRects = canvasOps.filter(function(o) {{
    return o.op === "fillRect" && o.fillStyle === "#2dccd3" && o.y === 25 && o.w === 3 && o.h === 14;
  }});
  var replayCursor = canvasOps.filter(function(o) {{
    return o.op === "stroke" && o.strokeStyle === "#2dccd3" && o.lineWidth === 2;
  }});
  console.log(JSON.stringify({{
    filteredCount: _renderCons.length,
    unfilteredCount: _renderAllCons.length,
    contactBarCount: contactRects.length,
    xs: contactRects.map(function(o) {{ return o.x; }}),
    expectedXs: [expectedPx(nowS - 43200) - 1, expectedPx(nowS - 7200) - 1],
    cursorX: replayCursor.length ? replayCursor[0].path[0][1] : null,
    expectedCursorX: expectedPx(nowS - 43200) + 0.5,
    seenAt2hIsFirst: seen["W:aa:bb:cc:02"] === nowS - 172800
  }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["filteredCount"], 1)
        self.assertEqual(res["unfilteredCount"], 2)
        self.assertEqual(res["contactBarCount"], 2)
        self.assertTrue(res["seenAt2hIsFirst"])
        self.assertAlmostEqual(res["cursorX"], res["expectedCursorX"], places=2)
        for got, exp in zip(res["xs"], res["expectedXs"]):
            self.assertAlmostEqual(got, exp, places=2)

    def test_tlc_tap_scrubbing_cursor_and_swipe_exclusion(self):
        html = _read_index_html()
        self.assertIn("#tlc{display:block;width:100%;max-width:100%;height:auto;cursor:pointer}", html)
        swipe_block = _extract_js_block(html, "function isEditableTarget(el){", "function loadKeysEnabled(){")

        script = _build_harness_prefix() + f"""
{swipe_block}
(function() {{
  var tlc = $("tlc");
  var listeners = {{}};
  tlc._tlcBound = false;
  tlc.addEventListener = function(type, fn) {{ listeners[type] = fn; }};
  tlc.getBoundingClientRect = function() {{ return {{ left: 100, width: 909 }}; }};
  bindTlcScrub();

  // 1. Clicking left legend gutter (cx = 30 < 56) should be ignored
  TM.on = false;
  TM.t = 0;
  tlc.onclick({{ clientX: 100 + 30 * (909 / 1818) }});
  var afterGutter = {{ on: TM.on, t: TM.t }};

  // 2. Clicking -6H (x = 56 + 0.75 * (1818 - 80)) should activate TM near 360m
  var x6h = 56 + 0.75 * (1818 - 80);
  tlc.onclick({{ clientX: 100 + x6h * (909 / 1818) }});
  var after6h = {{ on: TM.on, minAgo: tmMinAgo() }};

  // 3. Touch tap near NOW (x = 1818 - 24) should call tmLive() and preventDefault()
  var prevented = false;
  listeners.touchend({{
    changedTouches: [{{ clientX: 100 + (1818 - 24) * (909 / 1818) }}],
    preventDefault: function() {{ prevented = true; }}
  }});
  var afterNowTap = {{ on: TM.on, minAgo: tmMinAgo(), prevented: prevented }};

  // 4. Swipe exclusion check for #tlc
  var excluded = isSwipeExcludedTarget({{ nodeType: 1, id: "tlc", className: "", tagName: "CANVAS", parentNode: null }});

  console.log(JSON.stringify({{
    afterGutter: afterGutter,
    after6h: after6h,
    afterNowTap: afterNowTap,
    excluded: excluded
  }}));
}})();
"""
        res = _run_node(script)
        self.assertFalse(res["afterGutter"]["on"])
        self.assertEqual(res["afterGutter"]["t"], 0)
        self.assertTrue(res["after6h"]["on"])
        self.assertEqual(res["after6h"]["minAgo"], 360)
        self.assertFalse(res["afterNowTap"]["on"])
        self.assertEqual(res["afterNowTap"]["minAgo"], 0)
        self.assertTrue(res["afterNowTap"]["prevented"])
        self.assertTrue(res["excluded"])


if __name__ == "__main__":
    unittest.main()
