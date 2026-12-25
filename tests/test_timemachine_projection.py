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
    fetch_helper = _extract_js_block(html, "var _INFLIGHT_FETCH={};", "\nvar _HUD_SVG_NS=")
    spark_block = _extract_js_block(html, "function spark(){", "function timeline(cons,alerts){")
    timeline_block = _extract_js_block(html, "function timeline(cons,alerts){", "function renderWifi()")
    fm_block = fetch_helper + "\n" + _extract_js_block(html, "function fm(){", "setTimeout(function(){if(!document.hidden")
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
  var lteSampleT = replayT + 120;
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
    return o.op === "fillRect" && o.fillStyle === "#2dccd3" && o.y === 25 && o.w === 3 && o.h === 14;
  });

  // Fallback when TM_HISTS and HISTS are null: tmCons returns cons unchanged
  TM_HISTS = null;
  HISTS = null;
  var fallbackCons = tmCons(liveCons);
  canvasOps = [];
  timeline(fallbackCons, []);
  var fallbackRects = canvasOps.filter(function(o) {
    return o.op === "fillRect" && o.fillStyle === "#2dccd3" && o.y === 25 && o.w === 3 && o.h === 14;
  });

  console.log(JSON.stringify({
    replayedCount: replayed.length,
    replayedKeys: replayed.map(function(c) { return c.key; }),
    replayedFirsts: replayed.map(function(c) { return c.first; }),
    replayedLasts: replayed.map(function(c) { return c.last; }),
    expectedFirsts: [nowS - 250000, nowS - 14400],
    expectedLasts: [wifiSampleT, lteSampleT],
    rectXs: contactRects.map(function(o) { return o.x; }),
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
        self.assertTrue(res["liveUnmutated"])
        self.assertTrue(res["fallbackSameRef"])
        self.assertEqual(res["fallbackRectCount"], 2)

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


if __name__ == "__main__":
    unittest.main()
