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

  // Stale hist in spark() when live PHY is active (line 2062 branch)
  M.phy.vals = [-84, -82, -80];
  HIST = null;
  hist = [
    [nowS - 7200, 10, 1],
    [nowS - 3600, 40, 1]
  ];
  opsByCanvas.spk.length = 0;
  spark();
  var sparkStaleDiagX = opsByCanvas.spk.filter(function(o){ return o.op === 'fillText' && o.y >= 126; }).map(function(o){ return o.txt; });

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

        self.assertNotIn("NOW", res["sparkStaleDiagX"])
        self.assertEqual(res["sparkStaleDiagX"], ["-2h", "-1.5h", "-1h"])

        self.assertNotIn("NOW", res["sparkFallbackStaleX"])
        self.assertEqual(res["sparkFallbackStaleX"], ["-5h", "-3.5h", "-2h"])

        self.assertEqual(res["sparkFallbackFreshX"][0], "-1h")
        self.assertEqual(res["sparkFallbackFreshX"][-1], "NOW")


if __name__ == "__main__":
    unittest.main()
