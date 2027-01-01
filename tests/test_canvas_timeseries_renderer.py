#!/usr/bin/env python3
"""Automated Node canvas replay and strict-ES5 tests for TSChart, drawDW, spark(), and #phyBig."""

import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_js_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found: {end_marker!r}")
    return html[start:end]


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node],
        input=script_body,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


def _build_replay_prefix():
    html = _read_index_html()
    ts_block = _extract_js_block(html, "var TSChart=(function(){", "function fit(){}")
    spark_block = _extract_js_block(html, "function spark(){", "function timeline(cons,alerts){")
    lte_block = _extract_js_block(html, "function renderLte(){", "function renderAlerts(){")
    dw_block = _extract_js_block(html, "function drawDW(){", "function closeDrawer(){")
    return "\n".join([
        "var NOW = 1766000000000;",
        "var M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] }, ring: [] };",
        "var HIST = null;",
        "var DW = null;",
        "var hist = [];",
        "function esc(s){ return String(s == null ? '' : s); }",
        "function bandOf(){ return 'B1'; }",
        "function bandFreq(){ return null; }",
        "function ago(ts){ return Math.max(0, Math.round(NOW/1000 - ts)) + 's'; }",
        "function makeCtx(ops) {",
        "  var curPath = [];",
        "  return {",
        "    fillStyle: '', strokeStyle: '', lineWidth: 1, font: '',",
        "    fillRect: function(x,y,w,h){ ops.push({op:'fillRect', fillStyle:this.fillStyle, x:x, y:y, w:w, h:h}); },",
        "    strokeRect: function(x,y,w,h){ ops.push({op:'strokeRect', strokeStyle:this.strokeStyle, x:x, y:y, w:w, h:h}); },",
        "    fillText: function(t,x,y){ ops.push({op:'fillText', fillStyle:this.fillStyle, font:this.font, txt:String(t), x:x, y:y}); },",
        "    measureText: function(t){ return { width: String(t).length * 6 }; },",
        "    beginPath: function(){ curPath = []; },",
        "    moveTo: function(x,y){ curPath.push(['M', x, y]); },",
        "    lineTo: function(x,y){ curPath.push(['L', x, y]); },",
        "    stroke: function(){ ops.push({op:'stroke', strokeStyle:this.strokeStyle, lineWidth:this.lineWidth, path:curPath.slice()}); }",
        "  };",
        "}",
        "var opsByCanvas = { spk: [], phyBig: [], dwC: [] };",
        "var dims = { spk: [524, 132], phyBig: [820, 230], dwC: [860, 160] };",
        "var nodes = {};",
        "function $(id) {",
        "  if (!nodes[id]) {",
        "    var d = dims[id] || [0, 0];",
        "    var ops = opsByCanvas[id] || [];",
        "    var ctx = makeCtx(ops);",
        "    nodes[id] = { id: id, width: d[0], height: d[1], innerHTML: '', textContent: '', getContext: function(){ return ctx; } };",
        "  }",
        "  return nodes[id];",
        "}",
        ts_block,
        spark_block,
        lte_block,
        dw_block,
    ])


class TestCanvasTimeSeriesRenderer(unittest.TestCase):
    def test_strict_es5_syntax_in_tschart_and_charts(self):
        html = _read_index_html()
        blocks = [
            _extract_js_block(html, "var TSChart=(function(){", "function fit(){}"),
            _extract_js_block(html, "function spark(){", "function timeline(cons,alerts){"),
            _extract_js_block(html, "function renderLte(){", "function renderAlerts(){"),
            _extract_js_block(html, "function drawDW(){", "function closeDrawer(){"),
        ]
        for blk in blocks:
            self.assertNotIn("=>", blk)
            self.assertNotIn("`", blk)
            self.assertNotIn("...", blk)
            self.assertNotIn("Number.isFinite", blk)
            self.assertNotRegex(blk, r"\b(let|const)\b")

        # Validate full inline <script> parses cleanly in Node (piped via stdin)
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)
        node = shutil.which("node")
        if node:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                proc = subprocess.run(
                    [node, "-e", "var fs=require('fs'); new Function(fs.readFileSync(0,'utf8'));"],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, f"Script #{idx} syntax error: {proc.stderr}")

    def test_draw_dw_proportional_timestamp_projection_and_x_labels(self):
        script = _build_replay_prefix() + """
(function() {
  DW = { hist: [[0, -60], [60, -62], [36000, -80]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var ops = opsByCanvas.dwC;
  var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#FF4F00'; })[0];
  var xLabels = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });
  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    xLabels: xLabels
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 3)
        self.assertAlmostEqual(path[0][1], 20.0, places=2)
        # Middle point at t=60 of [0, 36000]: 20 + 820 * (60 / 36000) = 21.3667
        self.assertAlmostEqual(path[1][1], 21.37, places=2)
        self.assertAlmostEqual(path[2][1], 840.0, places=2)
        # Gap of 35940s (> 1800s) breaks the polyline with a fresh moveTo
        self.assertEqual(path[0][0], "M")
        self.assertEqual(path[1][0], "L")
        self.assertEqual(path[2][0], "M")
        self.assertGreaterEqual(len(res["xLabels"]), 3)
        self.assertIn("0s", res["xLabels"])
        self.assertIn("+10h", res["xLabels"])

    def test_draw_dw_null_and_nan_skip_with_line_break_and_guarded_readout(self):
        script = _build_replay_prefix() + """
(function() {
  DW = { hist: [[0, -85], [60, null], [120, NaN], [180, -82]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var ops = opsByCanvas.dwC;
  var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#FF4F00'; })[0];
  var cyan = ops.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#00FFCC'; });

  // Also verify trailing null does not corrupt latest readout
  DW = { hist: [[0, -85], [60, -82], [120, null]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var cyanTrailing = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#00FFCC'; });

  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    hasNaN: stroke ? stroke.path.some(function(p){ return isNaN(p[1]) || isNaN(p[2]); }) : false,
    hasY28Spike: stroke ? stroke.path.some(function(p){ return Math.abs(p[2] - 28) < 0.01; }) : false,
    cyanTexts: cyan.map(function(c){ return c.txt; }),
    cyanTrailingTexts: cyanTrailing.map(function(c){ return c.txt; })
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 2)
        self.assertEqual(path[0][0], "M")
        self.assertEqual(path[1][0], "M")  # fresh moveTo after null/NaN
        self.assertFalse(res["hasNaN"])
        self.assertFalse(res["hasY28Spike"])
        self.assertEqual(len(res["cyanTexts"]), 1)
        self.assertIn("-82 dBm", res["cyanTexts"][0])
        self.assertEqual(len(res["cyanTrailingTexts"]), 1)
        self.assertIn("-82 dBm", res["cyanTrailingTexts"][0])

    def test_spark_live_phy_null_bucketing_and_sample_window_label(self):
        script = _build_replay_prefix() + """
(function() {
  var singleBucket = TSChart.bucketIndexed([-90, null, -88], 1)[0];
  var threeBuckets = TSChart.bucketIndexed([-90, null, -88], 3);

  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [-90, null, -88] } };
  HIST = null;
  hist = [];
  opsByCanvas.spk.length = 0;
  spark();
  var ops = opsByCanvas.spk;
  var phyStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var phyBars = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === 'rgba(45,204,211,0.22)'; });
  var xTexts = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

  console.log(JSON.stringify({
    singleBucket: singleBucket,
    threeBuckets: threeBuckets,
    path: phyStroke ? phyStroke.path : [],
    barCount: phyBars.length,
    barYs: phyBars.map(function(b){ return b.y; }),
    xTexts: xTexts
  }));
})();
"""
        res = _run_node(script)
        sb = res["singleBucket"]
        self.assertTrue(sb["valid"])
        self.assertEqual(sb["lo"], -90)
        self.assertEqual(sb["hi"], -88)
        self.assertAlmostEqual(sb["av"], -89.0, places=4)

        tb = res["threeBuckets"]
        self.assertTrue(tb[0]["valid"])
        self.assertFalse(tb[1]["valid"])
        self.assertTrue(tb[2]["valid"])

        # Empty middle bucket skipped: 2 bars, 2 moveTo points (line break), no -40 dBm top spike (yTop+2 = 30)
        self.assertEqual(res["barCount"], 2)
        for by in res["barYs"]:
            self.assertGreater(by, 50)
        self.assertEqual(len(res["path"]), 2)
        self.assertEqual(res["path"][0][0], "M")
        self.assertEqual(res["path"][1][0], "M")
        self.assertTrue(any("RECENT 3 SAMPLES" in t for t in res["xTexts"]))

    def test_spark_24h_hist_fallback_does_not_crush_5min_diag_kb(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // 24-hour sparse HIST.phy (400 rows across 86400s => ~216s spacing)
  var phy24h = [];
  for (var i = 0; i < 400; i++) {
    phy24h.push([nowS - 86400 + i * (86400 / 399), -85 - (i % 10)]);
  }
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  HIST = { phy: phy24h };
  hist = [
    [nowS - 300, 10, 1],
    [nowS - 150, 50, 1],
    [nowS, 100, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var ops = opsByCanvas.spk;
  var diagStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; })[0];
  var xTexts = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });
  var allTexts = ops.filter(function(o){ return o.op === 'fillText'; }).map(function(o){ return o.txt; });

  var dxs = diagStroke.path.map(function(p){ return p[1]; });
  console.log(JSON.stringify({
    diagWidthPx: dxs[dxs.length - 1] - dxs[0],
    diagStartX: dxs[0],
    diagEndX: dxs[dxs.length - 1],
    xTexts: xTexts,
    allTexts: allTexts
  }));
})();
"""
        res = _run_node(script)
        # Session DIAG kB must span the full plot width (442px), not a 1.52px sliver
        self.assertAlmostEqual(res["diagStartX"], 40.0, places=2)
        self.assertAlmostEqual(res["diagEndX"], 482.0, places=2)
        self.assertAlmostEqual(res["diagWidthPx"], 442.0, places=2)
        self.assertGreaterEqual(len(res["xTexts"]), 3)
        self.assertIn("NOW", res["xTexts"])

    def test_phybig_hist_timestamp_projection_null_breaks_and_axis_labels(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  M = { state: { lte_cells: [] }, watchdog: { alerts: [] }, phy: { vals: [] }, ring: [] };
  HIST = {
    phy: [
      [nowS - 3600, -100],
      [nowS - 3540, -96],
      [nowS - 2000, null],
      [nowS - 1800, NaN],
      [nowS, -70]
    ]
  };
  opsByCanvas.phyBig.length = 0;
  renderLte();
  var ops = opsByCanvas.phyBig;
  var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#0a8a8e'; })[0];
  var yLabels = ops.filter(function(o){ return o.op === 'fillText' && o.x < 40; }).map(function(o){ return o.txt; });
  var xLabels = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 220; }).map(function(o){ return o.txt; });

  // Also check live M.phy.vals recent-sample-window label + null break
  M.phy.vals = [-80, null, -75];
  opsByCanvas.phyBig.length = 0;
  renderLte();
  var liveOps = opsByCanvas.phyBig;
  var liveStroke = liveOps.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#0a8a8e'; })[0];
  var liveXLabels = liveOps.filter(function(o){ return o.op === 'fillText' && o.y >= 220; }).map(function(o){ return o.txt; });

  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    hasNaN: stroke ? stroke.path.some(function(p){ return isNaN(p[1]) || isNaN(p[2]); }) : false,
    yLabels: yLabels,
    xLabels: xLabels,
    livePath: liveStroke ? liveStroke.path : [],
    liveXLabels: liveXLabels
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 3)
        self.assertFalse(res["hasNaN"])
        # Proportional X: xLeft=58, xRight=806 (pW=748); dt=60 of 3600 => 58 + 748*(60/3600) = 70.47
        self.assertAlmostEqual(path[0][1], 58.0, places=2)
        self.assertAlmostEqual(path[1][1], 58.0 + 748.0 * (60.0 / 3600.0), places=2)
        self.assertAlmostEqual(path[2][1], 806.0, places=2)
        # Clean line break across null/NaN -> third point starts with 'M'
        self.assertEqual(path[0][0], "M")
        self.assertEqual(path[1][0], "L")
        self.assertEqual(path[2][0], "M")
        # Y-axis dBm labels and X-axis time ticks present
        self.assertIn("-50 dBm", res["yLabels"])
        self.assertIn("-110 dBm", res["yLabels"])
        self.assertIn("-1h", res["xLabels"])
        self.assertIn("NOW", res["xLabels"])
        # Live mode: null break + recent sample window label
        self.assertEqual(len(res["livePath"]), 2)
        self.assertEqual(res["livePath"][0][0], "M")
        self.assertEqual(res["livePath"][1][0], "M")
        self.assertTrue(any("RECENT 3 SAMPLES" in t for t in res["liveXLabels"]))

    def test_spark_hist_phy_multi_hour_outage_and_isolated_post_outage_bucket(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // 24h span with:
  // - pre-outage cluster: [nowS - 86400 .. nowS - 72000] (every 600s)
  // - 6h outage:          (nowS - 72000 .. nowS - 50400)
  // - mid cluster:        [nowS - 50400 .. nowS - 36000] (every 600s)
  // - 10h outage:         (nowS - 36000 .. nowS)
  // - isolated post-outage bucket at nowS
  var phy = [];
  var t;
  for (t = nowS - 86400; t <= nowS - 72000; t += 600) phy.push([t, -82]);
  for (t = nowS - 50400; t <= nowS - 36000; t += 600) phy.push([t, -74]);
  phy.push([nowS, -68]);

  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  HIST = { phy: phy };
  hist = [];
  opsByCanvas.spk.length = 0;
  spark();
  var ops = opsByCanvas.spk;
  var phyStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var phyDots = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#2dccd3' && o.w === 2 && o.h === 2; });

  // Also test !ts fallback breaks on the same multi-hour outage
  var savedTS = TSChart;
  TSChart = null;
  opsByCanvas.spk.length = 0;
  spark();
  TSChart = savedTS;
  var fbStroke = opsByCanvas.spk.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];

  // Also verify 7-day continuous dense span does not split adjacent buckets
  var phy7d = [];
  for (var i = 0; i < 300; i++) {
    phy7d.push([nowS - 604800 + i * (604800 / 299), -85]);
  }
  HIST = { phy: phy7d };
  opsByCanvas.spk.length = 0;
  spark();
  var stroke7d = opsByCanvas.spk.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];

  console.log(JSON.stringify({
    path: phyStroke ? phyStroke.path : [],
    moveCount: phyStroke ? phyStroke.path.filter(function(p){ return p[0] === 'M'; }).length : 0,
    lineCount: phyStroke ? phyStroke.path.filter(function(p){ return p[0] === 'L'; }).length : 0,
    dots: phyDots,
    fbMoveCount: fbStroke ? fbStroke.path.filter(function(p){ return p[0] === 'M'; }).length : 0,
    fbLineCount: fbStroke ? fbStroke.path.filter(function(p){ return p[0] === 'L'; }).length : 0,
    moveCount7d: stroke7d ? stroke7d.path.filter(function(p){ return p[0] === 'M'; }).length : 0,
    lineCount7d: stroke7d ? stroke7d.path.filter(function(p){ return p[0] === 'L'; }).length : 0
  }));
})();
"""
        res = _run_node(script)
        # 3 disconnected segments (pre-outage cluster, mid cluster, isolated post-outage bucket) => 3 moveTos
        self.assertEqual(res["moveCount"], 3)
        self.assertGreater(res["lineCount"], 10)
        # Isolated post-outage bucket is last point in path and starts with 'M'
        self.assertEqual(res["path"][-1][0], "M")
        self.assertAlmostEqual(res["path"][-1][1], 482.0, places=2)
        # TSChart.drawSeries renders a 2x2 #2dccd3 dot for the isolated post-outage bucket
        self.assertEqual(len(res["dots"]), 1)
        self.assertAlmostEqual(res["dots"][0]["x"], res["path"][-1][1] - 1.0, places=2)
        self.assertAlmostEqual(res["dots"][0]["y"], res["path"][-1][2] - 1.0, places=2)
        # !ts fallback path also breaks into 3 segments
        self.assertEqual(res["fbMoveCount"], 3)
        self.assertGreater(res["fbLineCount"], 10)
        # 7-day continuous span stays unbroken (single moveTo)
        self.assertEqual(res["moveCount7d"], 1)
        self.assertGreater(res["lineCount7d"], 100)

    def test_spark_diag_kb_multi_hour_outage_and_short_span_continuity(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // Multi-hour DIAG kB span (6h) with a 3h outage in the middle
  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] } };
  HIST = null;
  hist = [
    [nowS - 21600, 10, 1],
    [nowS - 21000, 20, 1],
    [nowS - 10200, 40, 1],
    [nowS - 9600, 50, 1],
    [nowS, 80, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var ops = opsByCanvas.spk;
  var diagStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; })[0];
  var diagDots = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle.indexOf('226,27,121') >= 0 && o.w === 2 && o.h === 2; });

  // Also test !ts fallback breaks on the same multi-hour DIAG kB outage
  var savedTS = TSChart;
  TSChart = null;
  opsByCanvas.spk.length = 0;
  spark();
  TSChart = savedTS;
  var fbDiagStroke = opsByCanvas.spk.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; })[0];

  // Short <=1h span with a 2000s gap must stay continuous (gapSec === 0)
  hist = [
    [nowS - 3600, 10, 1],
    [nowS - 3000, 20, 1],
    [nowS - 1000, 40, 1],
    [nowS, 60, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var shortStroke = opsByCanvas.spk.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; })[0];

  console.log(JSON.stringify({
    path: diagStroke ? diagStroke.path : [],
    dots: diagDots,
    fbPath: fbDiagStroke ? fbDiagStroke.path : [],
    shortPath: shortStroke ? shortStroke.path : []
  }));
})();
"""
        res = _run_node(script)
        # 5 points: [0,1] connected (600s), 10800s outage => [2,3] connected (600s), 9600s outage => [4] isolated
        self.assertEqual([p[0] for p in res["path"]], ["M", "L", "M", "L", "M"])
        self.assertEqual(len(res["dots"]), 1)
        self.assertAlmostEqual(res["dots"][0]["x"], res["path"][-1][1] - 1.0, places=2)
        self.assertAlmostEqual(res["dots"][0]["y"], res["path"][-1][2] - 1.0, places=2)
        # !ts fallback produces the exact same break pattern
        self.assertEqual([p[0] for p in res["fbPath"]], ["M", "L", "M", "L", "M"])
        # <= 1h span keeps gapSec === 0 and stays completely continuous
        self.assertEqual([p[0] for p in res["shortPath"]], ["M", "L", "L", "L"])

    def test_fmt_time_tick_wall_clock_freshness_stale_single_and_skew(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  var out = {
    freshExact60Right: TSChart.fmtTimeTick(nowS - 60, nowS - 3660, nowS - 60, nowS),
    freshExact60Left: TSChart.fmtTimeTick(nowS - 3660, nowS - 3660, nowS - 60, nowS),
    stale61Right: TSChart.fmtTimeTick(nowS - 61, nowS - 3661, nowS - 61, nowS),
    stale2hRight: TSChart.fmtTimeTick(nowS - 7200, nowS - 10800, nowS - 7200, nowS),
    stale2hLeft: TSChart.fmtTimeTick(nowS - 10800, nowS - 10800, nowS - 7200, nowS),
    staleSingleTs: TSChart.fmtTimeTick(nowS - 7200, nowS - 7200, nowS - 7200, nowS),
    freshSingleTs: TSChart.fmtTimeTick(nowS - 10, nowS - 10, nowS - 10, nowS),
    skewRight: TSChart.fmtTimeTick(nowS + 25, nowS - 300, nowS + 25, nowS),
    skewFutureMid: TSChart.fmtTimeTick(nowS + 5, nowS - 300, nowS + 25, nowS),
    skewPastLeft: TSChart.fmtTimeTick(nowS - 300, nowS - 300, nowS + 25, nowS),
    skewSingleTs: TSChart.fmtTimeTick(nowS + 15, nowS + 15, nowS + 15, nowS),
    omittedNowSecRight: TSChart.fmtTimeTick(nowS - 7200, nowS - 10800, nowS - 7200),
    omittedNowSecLeft: TSChart.fmtTimeTick(nowS - 10800, nowS - 10800, nowS - 7200),
    relStart: TSChart.fmtTimeTick(0, 0, 36000, nowS),
    relEnd: TSChart.fmtTimeTick(36000, 0, 36000, nowS)
  };
  // Verify drawTimeTicks falls back to NOW/1000 when cfg.nowSec is omitted
  var tickOps = [];
  var ctx = makeCtx(tickOps);
  TSChart.drawTimeTicks(ctx, {
    xLeft: 20, xRight: 420, y: 100,
    tMin: nowS - 10800, tMax: nowS - 7200, count: 3
  });
  out.drawFallbackNow = tickOps.filter(function(o){ return o.op === 'fillText'; }).map(function(o){ return o.txt; });
  console.log(JSON.stringify(out));
})();
"""
        res = _run_node(script)
        self.assertEqual(res["freshExact60Right"], "NOW")
        self.assertEqual(res["freshExact60Left"], "-1h")
        self.assertEqual(res["stale61Right"], "-1m")
        self.assertEqual(res["stale2hRight"], "-2h")
        self.assertEqual(res["stale2hLeft"], "-3h")
        self.assertEqual(res["staleSingleTs"], "-2h")
        self.assertEqual(res["freshSingleTs"], "NOW")
        self.assertEqual(res["skewRight"], "NOW")
        self.assertEqual(res["skewFutureMid"], "NOW")
        self.assertEqual(res["skewPastLeft"], "-5m")
        self.assertEqual(res["skewSingleTs"], "NOW")
        self.assertEqual(res["omittedNowSecRight"], "NOW")
        self.assertEqual(res["omittedNowSecLeft"], "-1h")
        self.assertEqual(res["relStart"], "0s")
        self.assertEqual(res["relEnd"], "+10h")
        self.assertEqual(res["drawFallbackNow"], ["-3h", "-2.5h", "-2h"])

    def test_draw_dw_stale_departed_contact_uses_wall_clock_ages_and_fallback(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // Departed contact last seen 2h ago (history from -4h to -2h)
  DW = {
    hist: [
      [nowS - 14400, -88],
      [nowS - 10800, -76],
      [nowS - 7200, -64]
    ]
  };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var staleX = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });

  // Fresh contact last seen 20s ago still labels right edge NOW
  DW = {
    hist: [
      [nowS - 3620, -82],
      [nowS - 1820, -74],
      [nowS - 20, -62]
    ]
  };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var freshX = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });

  // Clock-skewed contact (tMax slightly ahead of NOW) clamps cleanly to NOW
  DW = {
    hist: [
      [nowS - 600, -80],
      [nowS + 15, -65]
    ]
  };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var skewX = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });

  // TSChart-absent fallback on departed contact
  var savedTS = TSChart;
  TSChart = null;
  DW = {
    hist: [
      [nowS - 14400, -88],
      [nowS - 7200, -64]
    ]
  };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var fallbackStaleX = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });

  // TSChart-absent fallback on fresh contact
  DW = {
    hist: [
      [nowS - 3600, -88],
      [nowS - 10, -64]
    ]
  };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var fallbackFreshX = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; });
  TSChart = savedTS;

  console.log(JSON.stringify({
    staleX: staleX,
    freshX: freshX,
    skewX: skewX,
    fallbackStaleX: fallbackStaleX,
    fallbackFreshX: fallbackFreshX
  }));
})();
"""
        res = _run_node(script)
        self.assertNotIn("NOW", res["staleX"])
        self.assertEqual(res["staleX"][0], "-4h")
        self.assertEqual(res["staleX"][-1], "-2h")
        self.assertIn("NOW", res["freshX"])
        self.assertEqual(res["freshX"][-1], "NOW")
        self.assertEqual(res["skewX"][-1], "NOW")
        self.assertFalse(any(t.startswith("--") or t == "-0s" for t in res["skewX"]))
        self.assertNotIn("NOW", res["fallbackStaleX"])
        self.assertEqual(res["fallbackStaleX"][0], "-4h")
        self.assertEqual(res["fallbackStaleX"][-1], "-2h")
        self.assertEqual(res["fallbackFreshX"][-1], "NOW")

    def test_stale_phy_and_hist_in_render_lte_and_spark(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // Stale HIST.phy from -5h to -2h in renderLte()
  M = { state: { lte_cells: [] }, watchdog: { alerts: [] }, phy: { vals: [] }, ring: [] };
  HIST = {
    phy: [
      [nowS - 18000, -98],
      [nowS - 14400, -90],
      [nowS - 7200, -82]
    ]
  };
  opsByCanvas.phyBig.length = 0;
  renderLte();
  var lteStaleX = opsByCanvas.phyBig.filter(function(o){ return o.op === 'fillText' && o.y >= 220; }).map(function(o){ return o.txt; });

  // Stale HIST.phy in spark() with TSChart
  hist = [];
  opsByCanvas.spk.length = 0;
  spark();
  var sparkStaleX = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

  // Stale hist in spark() when live PHY is active (dual-trace mode)
  M.phy.vals = [-84, -82, -80];
  HIST = null;
  hist = [
    [nowS - 7200, 10, 1],
    [nowS - 3600, 40, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var sparkStaleDiagX = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });
  var sparkStaleDiagHdr = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y <= 20 && o.fillStyle === '#ff4d9e'; }).map(function(o){ return o.txt; });

  // Stale HIST.phy in spark() with TSChart-absent fallback
  var savedTS = TSChart;
  TSChart = null;
  M.phy.vals = [];
  HIST = {
    phy: [
      [nowS - 18000, -98],
      [nowS - 7200, -82]
    ]
  };
  hist = [];
  opsByCanvas.spk.length = 0;
  spark();
  var sparkFallbackStaleX = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

  // Fresh HIST.phy in spark() with TSChart-absent fallback
  HIST = {
    phy: [
      [nowS - 3600, -98],
      [nowS - 15, -82]
    ]
  };
  opsByCanvas.spk.length = 0;
  spark();
  var sparkFallbackFreshX = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });
  TSChart = savedTS;

  console.log(JSON.stringify({
    lteStaleX: lteStaleX,
    sparkStaleX: sparkStaleX,
    sparkStaleDiagX: sparkStaleDiagX,
    sparkStaleDiagHdr: sparkStaleDiagHdr,
    sparkFallbackStaleX: sparkFallbackStaleX,
    sparkFallbackFreshX: sparkFallbackFreshX
  }));
})();
"""
        res = _run_node(script)
        self.assertNotIn("NOW", res["lteStaleX"])
        self.assertEqual(res["lteStaleX"][0], "-5h")
        self.assertEqual(res["lteStaleX"][-1], "-2h")

        self.assertNotIn("NOW", res["sparkStaleX"])
        self.assertEqual(res["sparkStaleX"], ["-5h", "-3.5h", "-2h"])

        self.assertEqual(res["sparkStaleDiagX"], ["OLDEST", "PHY: RECENT 3 SAMPLES", "LATEST"])
        self.assertIn("DIAG -2h..-1h", res["sparkStaleDiagHdr"])

        self.assertNotIn("NOW", res["sparkFallbackStaleX"])
        self.assertEqual(res["sparkFallbackStaleX"], ["-5h", "-3.5h", "-2h"])

        self.assertEqual(res["sparkFallbackFreshX"][0], "-1h")
        self.assertEqual(res["sparkFallbackFreshX"][-1], "NOW")

    def test_draw_time_ticks_dedup_short_spans_zero_span_and_fallbacks(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  function runTicks(tMin, tMax, count, xLeft, xRight) {
    var ops = [];
    var ctx = makeCtx(ops);
    TSChart.drawTimeTicks(ctx, {
      xLeft: xLeft != null ? xLeft : 40,
      xRight: xRight != null ? xRight : 482,
      y: 130,
      tickY: 118,
      tMin: tMin,
      tMax: tMax,
      nowSec: nowS,
      count: count
    });
    return {
      labels: ops.filter(function(o){ return o.op === 'fillText'; }),
      ticks: ops.filter(function(o){ return o.op === 'fillRect'; })
    };
  }

  var out = {
    s0_c3: runTicks(nowS, nowS, 3),
    s0_c5: runTicks(nowS, nowS, 5),
    s0_stale: runTicks(nowS - 7200, nowS - 7200, 5),
    s1_c3: runTicks(nowS - 1, nowS, 3),
    s1_c5: runTicks(nowS - 1, nowS, 5),
    s2_c3: runTicks(nowS - 2, nowS, 3),
    s2_c5: runTicks(nowS - 2, nowS, 5),
    s3_c3: runTicks(nowS - 3, nowS, 3),
    s3_c5: runTicks(nowS - 3, nowS, 5),
    narrow_c5: runTicks(nowS - 3600, nowS, 5, 40, 92)
  };

  // TSChart-absent fallbacks for 0s and 1s spans in spark() and drawDW()
  var savedTS = TSChart;
  TSChart = null;

  M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [] }, ring: [] };
  HIST = null;
  hist = [[nowS, 100, 1], [nowS, 120, 1]];
  opsByCanvas.spk.length = 0;
  spark();
  out.spkFallback0s = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; });

  hist = [[nowS - 1, 100, 1], [nowS, 120, 1]];
  opsByCanvas.spk.length = 0;
  spark();
  out.spkFallback1s = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; });

  DW = { hist: [[nowS - 7200, -80], [nowS - 7200, -76]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  out.dwFallbackStale0s = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; });

  DW = { hist: [[nowS - 1, -80], [nowS, -76]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  out.dwFallback1s = opsByCanvas.dwC.filter(function(o){ return o.op === 'fillText' && o.y >= 150; });

  TSChart = savedTS;
  console.log(JSON.stringify(out));
})();
"""
        res = _run_node(script)

        def texts(entry):
            return [o["txt"] for o in entry["labels"]]

        def assert_no_overlap(labels):
            for idx in range(1, len(labels)):
                prev = labels[idx - 1]
                cur = labels[idx]
                prev_right = prev["x"] + len(prev["txt"]) * 6
                self.assertLessEqual(prev_right, cur["x"], f"Overlap between {prev} and {cur}")
                self.assertNotEqual(prev["txt"], cur["txt"], f"Adjacent duplicate in {labels}")

        # 0s span: single right-edge tick at xRight=482
        self.assertEqual(texts(res["s0_c3"]), ["NOW"])
        self.assertEqual(len(res["s0_c3"]["ticks"]), 1)
        self.assertEqual(res["s0_c3"]["ticks"][0]["x"], 482)
        self.assertEqual(texts(res["s0_c5"]), ["NOW"])
        self.assertEqual(texts(res["s0_stale"]), ["-2h"])
        self.assertEqual(res["s0_stale"]["ticks"][0]["x"], 482)

        # 1s span: preserves rightmost NOW at xRight=482 instead of dropping NOW
        self.assertEqual(texts(res["s1_c3"]), ["-1s", "NOW"])
        self.assertEqual(texts(res["s1_c5"]), ["-1s", "NOW"])
        self.assertEqual(res["s1_c5"]["ticks"][-1]["x"], 482)
        assert_no_overlap(res["s1_c5"]["labels"])

        # 2s and 3s spans: distinct, non-overlapping labels ending with NOW
        self.assertEqual(texts(res["s2_c3"]), ["-2s", "-1s", "NOW"])
        self.assertEqual(texts(res["s2_c5"]), ["-2s", "-1s", "NOW"])
        self.assertEqual(texts(res["s3_c3"]), ["-3s", "-2s", "NOW"])
        self.assertEqual(texts(res["s3_c5"]), ["-3s", "-2s", "-1s", "NOW"])
        for k in ("s2_c3", "s2_c5", "s3_c3", "s3_c5", "narrow_c5"):
            assert_no_overlap(res[k]["labels"])
            self.assertEqual(res[k]["labels"][-1]["txt"], "NOW")
            self.assertEqual(len(res[k]["ticks"]), len(res[k]["labels"]))

        # TSChart-absent fallbacks
        self.assertEqual([o["txt"] for o in res["spkFallback0s"]], ["NOW"])
        self.assertEqual([o["txt"] for o in res["spkFallback1s"]], ["-1s", "NOW"])
        self.assertEqual([o["txt"] for o in res["dwFallbackStale0s"]], ["-2h"])
        self.assertEqual([o["txt"] for o in res["dwFallback1s"]], ["-1s", "NOW"])

    def test_zero_span_series_rendering_across_spk_phybig_and_dwc(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);

  // Direct TSChart.drawSeries zero-span: flat values -> marker at xRight
  var flatOps = [];
  TSChart.drawSeries(makeCtx(flatOps), [[nowS, -80], [nowS, -80]], {
    xLeft: 58, xRight: 806, yTop: 20, yBot: 206, yMin: -130, yMax: -20,
    timed: true, tMin: nowS, tSpan: 0, strokeStyle: '#0a8a8e', lineWidth: 2
  });

  // Direct TSChart.drawSeries zero-span: varying values -> vertical range stroke + marker at xRight
  var rangeOps = [];
  TSChart.drawSeries(makeCtx(rangeOps), [[nowS, -100], [nowS, -60]], {
    xLeft: 58, xRight: 806, yTop: 20, yBot: 206, yMin: -130, yMax: -20,
    timed: true, tMin: nowS, tSpan: 0, strokeStyle: '#0a8a8e', lineWidth: 2
  });

  // #spk zero-span DIAG kB with no multi-point phyPts -> horizontal reference line + right-edge marker + single NOW tick
  M = { state: { lte_cells: [] }, watchdog: { alerts: [] }, phy: { vals: [] }, ring: [] };
  HIST = null;
  hist = [[nowS, 471, 1], [nowS, 471, 1]];
  opsByCanvas.spk.length = 0;
  spark();
  var spkOps = opsByCanvas.spk.slice();

  // #phyBig zero-span HIST.phy -> visible marker/range at xRight=806 + single tick
  HIST = { phy: [[nowS, -92], [nowS, -74]] };
  opsByCanvas.phyBig.length = 0;
  renderLte();
  var phyBigOps = opsByCanvas.phyBig.slice();

  // #dwC zero-span DW.hist with TSChart -> visible marker/range at xRight=840 + single tick
  DW = { hist: [[nowS, -88], [nowS, -70]] };
  opsByCanvas.dwC.length = 0;
  drawDW();
  var dwOps = opsByCanvas.dwC.slice();

  // #dwC zero-span DW.hist with TSChart === null fallback -> visible marker/range at xRight=840 + single tick
  var savedTS = TSChart;
  TSChart = null;
  opsByCanvas.dwC.length = 0;
  drawDW();
  var dwFallbackOps = opsByCanvas.dwC.slice();
  TSChart = savedTS;

  console.log(JSON.stringify({
    flatOps: flatOps,
    rangeOps: rangeOps,
    spkStrokes: spkOps.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; }),
    spkDots: spkOps.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#e21b79'; }),
    spkX: spkOps.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; }),
    phyBigStrokes: phyBigOps.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#0a8a8e'; }),
    phyBigDots: phyBigOps.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#0a8a8e'; }),
    phyBigX: phyBigOps.filter(function(o){ return o.op === 'fillText' && o.y >= 220; }).map(function(o){ return o.txt; }),
    dwStrokes: dwOps.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#FF4F00'; }),
    dwDots: dwOps.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#FF4F00'; }),
    dwX: dwOps.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; }),
    dwFallbackStrokes: dwFallbackOps.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#FF4F00'; }),
    dwFallbackDots: dwFallbackOps.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#FF4F00'; }),
    dwFallbackX: dwFallbackOps.filter(function(o){ return o.op === 'fillText' && o.y >= 150; }).map(function(o){ return o.txt; })
  }));
})();
"""
        res = _run_node(script)

        # Flat zero-span: no 0px stroke, 4x4 dot at xRight (806 - 2 = 804)
        self.assertEqual([o for o in res["flatOps"] if o["op"] == "stroke"], [])
        flat_dots = [o for o in res["flatOps"] if o["op"] == "fillRect"]
        self.assertEqual(len(flat_dots), 1)
        self.assertEqual(flat_dots[0]["x"], 804)
        self.assertEqual(flat_dots[0]["w"], 4)

        # Varying zero-span: vertical range stroke at xRight=806 + 4x4 dot at xRight
        range_strokes = [o for o in res["rangeOps"] if o["op"] == "stroke"]
        self.assertEqual(len(range_strokes), 1)
        self.assertEqual(range_strokes[0]["path"][0][1], 806)
        self.assertEqual(range_strokes[0]["path"][1][1], 806)
        self.assertNotEqual(range_strokes[0]["path"][0][2], range_strokes[0]["path"][1][2])

        # #spk zero-span: horizontal reference line across 40..482 + right-edge dot at 480 + single NOW tick
        self.assertEqual(len(res["spkStrokes"]), 1)
        self.assertEqual(res["spkStrokes"][0]["path"][0][1], 40)
        self.assertEqual(res["spkStrokes"][0]["path"][1][1], 482)
        self.assertEqual(len(res["spkDots"]), 1)
        self.assertEqual(res["spkDots"][0]["x"], 480)
        self.assertEqual(res["spkX"], ["NOW"])

        # #phyBig zero-span: vertical range stroke + dot at xRight=806 + single NOW tick
        self.assertEqual(len(res["phyBigStrokes"]), 1)
        self.assertEqual(res["phyBigStrokes"][0]["path"][0][1], 806)
        self.assertEqual(len(res["phyBigDots"]), 1)
        self.assertEqual(res["phyBigDots"][0]["x"], 804)
        self.assertEqual(res["phyBigX"], ["NOW"])

        # #dwC zero-span (TSChart and fallback): vertical range stroke + dot at xRight=840 + single NOW tick
        for strokes, dots, x_lbls in (
            (res["dwStrokes"], res["dwDots"], res["dwX"]),
            (res["dwFallbackStrokes"], res["dwFallbackDots"], res["dwFallbackX"]),
        ):
            self.assertEqual(len(strokes), 1)
            self.assertEqual(strokes[0]["path"][0][1], 840)
            self.assertEqual(len(dots), 1)
            self.assertEqual(dots[0]["x"], 838)
            self.assertEqual(x_lbls, ["NOW"])

    def test_spark_live_dual_trace_honest_axis_and_diag_header_range(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  function runDual(histPts, useFallback) {
    var savedTS = TSChart;
    if (useFallback) TSChart = null;
    M = { state: {}, watchdog: { alerts: [] }, phy: { vals: [-88, -84, -80, -76] }, ring: [] };
    HIST = null;
    hist = histPts;
    opsByCanvas.spk.length = 0;
    spark();
    var ops = opsByCanvas.spk.slice();
    TSChart = savedTS;
    return {
      xTexts: ops.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; }),
      diagHdr: ops.filter(function(o){ return o.op === 'fillText' && o.y <= 20 && o.fillStyle === '#ff4d9e'; }).map(function(o){ return o.txt; }),
      diagStrokes: ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; }),
      diagDots: ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#e21b79'; })
    };
  }

  console.log(JSON.stringify({
    fresh5m: runDual([[nowS - 300, 10, 1], [nowS, 50, 1]], false),
    stale2h: runDual([[nowS - 7200, 10, 1], [nowS - 3600, 40, 1]], false),
    zeroFresh: runDual([[nowS, 200, 1], [nowS, 200, 1]], false),
    zeroStale: runDual([[nowS - 7200, 200, 1], [nowS - 7200, 200, 1]], false),
    fallbackFresh: runDual([[nowS - 300, 10, 1], [nowS, 50, 1]], true)
  }));
})();
"""
        res = _run_node(script)
        expected_x = ["OLDEST", "PHY: RECENT 4 SAMPLES", "LATEST"]

        self.assertEqual(res["fresh5m"]["xTexts"], expected_x)
        self.assertIn("DIAG -5m..NOW", res["fresh5m"]["diagHdr"])

        self.assertEqual(res["stale2h"]["xTexts"], expected_x)
        self.assertIn("DIAG -2h..-1h", res["stale2h"]["diagHdr"])

        self.assertEqual(res["zeroFresh"]["xTexts"], expected_x)
        self.assertIn("DIAG NOW", res["zeroFresh"]["diagHdr"])
        self.assertEqual(len(res["zeroFresh"]["diagStrokes"]), 1)
        self.assertEqual(len(res["zeroFresh"]["diagDots"]), 1)

        self.assertEqual(res["zeroStale"]["xTexts"], expected_x)
        self.assertIn("DIAG -2h", res["zeroStale"]["diagHdr"])

        self.assertEqual(res["fallbackFresh"]["xTexts"], expected_x)
        self.assertIn("DIAG -5m..NOW", res["fallbackFresh"]["diagHdr"])

    def test_draw_dw_dynamic_y_axis_bounds_and_null_row_filtering(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  function runDW(histPts, useFallback) {
    var savedTS = TSChart;
    if (useFallback) TSChart = null;
    DW = { hist: histPts };
    opsByCanvas.dwC.length = 0;
    drawDW();
    var ops = opsByCanvas.dwC.slice();
    TSChart = savedTS;
    var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#FF4F00'; })[0];
    var yLabels = ops.filter(function(o){ return o.op === 'fillText' && o.x === 8; }).map(function(o){ return o.txt; });
    var allTexts = ops.filter(function(o){ return o.op === 'fillText'; }).map(function(o){ return o.txt; });
    var gridY = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#0a2224' && o.h === 1; }).map(function(o){ return o.y; });
    return {
      path: stroke ? stroke.path : [],
      yLabels: yLabels,
      allTexts: allTexts,
      gridY: gridY
    };
  }

  var lteSeries = [
    [nowS - 300, -132],
    [nowS - 200, -124],
    [nowS - 100, -118],
    [nowS, -115]
  ];
  var lteFloor140 = [
    [nowS - 200, -140],
    [nowS - 100, -135],
    [nowS, -128]
  ];
  var strongSeries = [
    [nowS - 200, -45],
    [nowS - 100, -25],
    [nowS, -20]
  ];
  var wifiSeries = [
    [nowS - 200, -95],
    [nowS - 100, -70],
    [nowS, -45]
  ];
  var nullMixedSeries = [
    null,
    [nowS, -115],
    [nowS - 200, null],
    "bad-row",
    [nowS - 300, -132],
    [nowS - 100, -124]
  ];
  var nullOnlySeries = [null, null, [NaN, -90]];

  console.log(JSON.stringify({
    lteTS: runDW(lteSeries, false),
    lteFB: runDW(lteSeries, true),
    lte140TS: runDW(lteFloor140, false),
    lte140FB: runDW(lteFloor140, true),
    strongTS: runDW(strongSeries, false),
    strongFB: runDW(strongSeries, true),
    wifiTS: runDW(wifiSeries, false),
    wifiFB: runDW(wifiSeries, true),
    nullMixedTS: runDW(nullMixedSeries, false),
    nullMixedFB: runDW(nullMixedSeries, true),
    nullOnlyTS: runDW(nullOnlySeries, false),
    nullOnlyFB: runDW(nullOnlySeries, true)
  }));
})();
"""
        res = _run_node(script)

        # 1. LTE RSRP below -110 dBm: [-132, -124, -118, -115] -> scale [-140, -85, -30], not clamped at yBot=140
        for key in ("lteTS", "lteFB"):
            r = res[key]
            self.assertEqual(r["yLabels"], ["-140 dBm", "-85 dBm", "-30 dBm"])
            self.assertEqual(len(r["path"]), 4)
            ys = [p[2] for p in r["path"]]
            self.assertGreater(ys[0], ys[1])
            self.assertGreater(ys[1], ys[2])
            self.assertGreater(ys[2], ys[3])
            for y in ys:
                self.assertLess(y, 140.0)
                self.assertGreater(y, 28.0)
            self.assertEqual(sorted(r["gridY"]), [28, 84, 140])

        # 2. LTE RSRP at -140 dBm boundary: [-140, -135, -128] -> scale [-140, -85, -30], -140 maps to yBot=140 while -135/-128 rise above it
        for key in ("lte140TS", "lte140FB"):
            r = res[key]
            self.assertEqual(r["yLabels"], ["-140 dBm", "-85 dBm", "-30 dBm"])
            ys = [p[2] for p in r["path"]]
            self.assertAlmostEqual(ys[0], 140.0, places=2)
            self.assertLess(ys[1], 140.0)
            self.assertLess(ys[2], ys[1])

        # 3. Strong readings above -30 dBm: [-45, -25, -20] -> scale [-110, -65, -20]
        for key in ("strongTS", "strongFB"):
            r = res[key]
            self.assertEqual(r["yLabels"], ["-110 dBm", "-65 dBm", "-20 dBm"])
            ys = [p[2] for p in r["path"]]
            self.assertGreater(ys[0], ys[1])
            self.assertGreater(ys[1], ys[2])
            self.assertAlmostEqual(ys[2], 28.0, places=2)
            self.assertGreater(ys[1], 28.0)

        # 4. Wi-Fi series within [-110, -30] dBm keeps exact default labels
        for key in ("wifiTS", "wifiFB"):
            r = res[key]
            self.assertEqual(r["yLabels"], ["-110 dBm", "-70 dBm", "-30 dBm"])
            self.assertEqual(len(r["path"]), 3)

        # 5. Null/malformed rows filtered before sorting, while [ts, null] preserves line break
        for key in ("nullMixedTS", "nullMixedFB"):
            r = res[key]
            self.assertEqual(r["yLabels"], ["-140 dBm", "-85 dBm", "-30 dBm"])
            self.assertEqual(len(r["path"]), 3)
            self.assertEqual(r["path"][0][0], "M")
            self.assertEqual(r["path"][1][0], "M")  # fresh moveTo after [nowS - 200, null]
            self.assertEqual(r["path"][2][0], "L")

        # 6. All-null rows render collecting placeholder without throwing
        for key in ("nullOnlyTS", "nullOnlyFB"):
            self.assertIn("NO HISTORY YET - COLLECTING", res[key]["allTexts"])

    def test_spark_prefers_live_phy_pts_aligned_with_diag_kb_and_falls_back_to_vals(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  // Irregular live PHY bursts aligned on the same 300s session window as DIAG kB
  M = {
    state: {},
    watchdog: { alerts: [] },
    phy: {
      vals: [-92, -88, -76],
      pts: [[nowS - 300, -92], [nowS - 270, -88], [nowS - 150, null], [nowS, -76]]
    }
  };
  HIST = null;
  hist = [
    [nowS - 300, 10, 1],
    [nowS - 150, 50, 1],
    [nowS, 100, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var ops = opsByCanvas.spk;
  var phyStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var diagStroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle.indexOf('226,27,121') >= 0; })[0];
  var xTexts = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

  // Fallback to legacy M.phy.vals when pts is absent
  M.phy = { vals: [-90, null, -84] };
  opsByCanvas.spk.length = 0;
  spark();
  var fbXTexts = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

  console.log(JSON.stringify({
    phyPath: phyStroke ? phyStroke.path : [],
    diagPath: diagStroke ? diagStroke.path : [],
    xTexts: xTexts,
    fbXTexts: fbXTexts
  }));
})();
"""
        res = _run_node(script)
        phy_path = res["phyPath"]
        diag_path = res["diagPath"]
        self.assertEqual(len(phy_path), 3)
        self.assertEqual(len(diag_path), 3)
        # Shared wall-clock X bounds: xLeft=40, xRight=482 (pW=442)
        self.assertAlmostEqual(phy_path[0][1], 40.0, places=2)
        self.assertAlmostEqual(diag_path[0][1], 40.0, places=2)
        # Second PHY point at +30s of 300s => 40 + 442 * 0.1 = 84.2px (NOT stretched to midpoint 261px!)
        self.assertAlmostEqual(phy_path[1][1], 40.0 + 442.0 * (30.0 / 300.0), places=2)
        self.assertAlmostEqual(phy_path[2][1], 482.0, places=2)
        self.assertAlmostEqual(diag_path[2][1], 482.0, places=2)
        self.assertIn("NOW", res["xTexts"])
        self.assertIn("-5m", res["xTexts"])
        self.assertFalse(any("RECENT" in t for t in res["xTexts"]))
        # Legacy vals fallback uses RECENT sample window label
        self.assertTrue(any("RECENT 3 SAMPLES" in t for t in res["fbXTexts"]))

    def test_phybig_prefers_live_phy_pts_with_time_ticks_and_null_breaks(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  M = {
    state: { lte_cells: [] },
    watchdog: { alerts: [] },
    phy: {
      vals: [-95, -90, -72],
      pts: [
        [nowS - 600, -95],
        [nowS - 540, -90],
        [nowS - 300, null],
        [nowS - 240, NaN],
        [nowS, -72]
      ]
    },
    ring: []
  };
  HIST = null;
  opsByCanvas.phyBig.length = 0;
  renderLte();
  var ops = opsByCanvas.phyBig;
  var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#0a8a8e'; })[0];
  var yLabels = ops.filter(function(o){ return o.op === 'fillText' && o.x < 40; }).map(function(o){ return o.txt; });
  var xLabels = ops.filter(function(o){ return o.op === 'fillText' && o.y >= 220; }).map(function(o){ return o.txt; });

  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    hasNaN: stroke ? stroke.path.some(function(p){ return isNaN(p[1]) || isNaN(p[2]); }) : false,
    yLabels: yLabels,
    xLabels: xLabels
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 3)
        self.assertFalse(res["hasNaN"])
        # Proportional X: xLeft=58, xRight=806 (pW=748); dt=60 of 600 => 58 + 748 * 0.1 = 132.8
        self.assertAlmostEqual(path[0][1], 58.0, places=2)
        self.assertAlmostEqual(path[1][1], 58.0 + 748.0 * (60.0 / 600.0), places=2)
        self.assertAlmostEqual(path[2][1], 806.0, places=2)
        # Clean line break across null/NaN -> third point starts with 'M'
        self.assertEqual(path[0][0], "M")
        self.assertEqual(path[1][0], "L")
        self.assertEqual(path[2][0], "M")
        self.assertIn("-50 dBm", res["yLabels"])
        self.assertIn("-110 dBm", res["yLabels"])
        self.assertIn("-10m", res["xLabels"])
        self.assertIn("NOW", res["xLabels"])
        self.assertFalse(any("RECENT" in t for t in res["xLabels"]))


if __name__ == "__main__":
    unittest.main()
