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
    tm_block = _extract_js_block(html, "var TM_HISTS=null", "var _renderCons=null")
    timeline_block = _extract_js_block(html, "function timeline(cons,alerts){", "function renderWifi()")
    fm_block = _extract_js_block(html, "function fm(){", "setTimeout(function(){if(!document.hidden")
    return tm_block, timeline_block, fm_block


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
    html = _read_index_html()
    etag_block = _extract_js_block(html, "var _JSON_ETAGS={};", "var M=null,")
    tm_block, timeline_block, fm_block = _extract_tm_and_timeline_snippets()
    return f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var NOW = FIXED_NOW_MS;
var VIEW = "hud";
var M = {{ state: {{}}, watchdog: {{ alerts: [] }} }};
var HIST = null;
var HISTS = {{}};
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

{etag_block}
{tm_block}
{timeline_block}
{fm_block}
"""


class TestTimeMachineProjection(unittest.TestCase):
    def test_es5_syntax_chrome56(self):
        tm_block, timeline_block, _ = _extract_tm_and_timeline_snippets()
        combined = tm_block + "\n" + timeline_block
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


if __name__ == "__main__":
    unittest.main()
