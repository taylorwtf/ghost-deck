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
  var yLabels = ops.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#5fa8a6' && o.y < 150; });
  var cyan = ops.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#00FFCC'; });

  // Also verify non-TSChart fallback renders aligned Y-axis labels inside the left gutter
  var savedTSChart = TSChart;
  TSChart = null;
  opsByCanvas.dwC.length = 0;
  drawDW();
  TSChart = savedTSChart;
  var fbOps = opsByCanvas.dwC;
  var fbYLabels = fbOps.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#5fa8a6' && o.y < 150; });
  var fbCyan = fbOps.filter(function(o){ return o.op === 'fillText' && o.fillStyle === '#00FFCC'; });

  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    xLabels: xLabels,
    yLabels: yLabels,
    cyan: cyan,
    fbYLabels: fbYLabels,
    fbCyan: fbCyan
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 3)
        self.assertAlmostEqual(path[0][1], 58.0, places=2)
        # Middle point at t=60 of [0, 36000]: 58 + 782 * (60 / 36000) = 59.3033
        self.assertAlmostEqual(path[1][1], 58.0 + 782.0 * (60.0 / 36000.0), places=2)
        self.assertAlmostEqual(path[2][1], 840.0, places=2)
        # Gap of 35940s (> 1800s) breaks the polyline with a fresh moveTo
        self.assertEqual(path[0][0], "M")
        self.assertEqual(path[1][0], "L")
        self.assertEqual(path[2][0], "M")
        self.assertGreaterEqual(len(res["xLabels"]), 3)
        self.assertIn("0s", res["xLabels"])
        self.assertIn("+10h", res["xLabels"])

        expected_y = {"-30 dBm": 31, "-70 dBm": 87, "-110 dBm": 143}
        for label_set_name in ("yLabels", "fbYLabels"):
            y_labels = res[label_set_name]
            self.assertEqual(len(y_labels), 3, label_set_name)
            by_txt = {lbl["txt"]: lbl for lbl in y_labels}
            self.assertEqual(set(by_txt.keys()), set(expected_y.keys()), label_set_name)
            for txt, exp_y in expected_y.items():
                lbl = by_txt[txt]
                self.assertEqual(lbl["x"], 4, label_set_name)
                self.assertEqual(lbl["y"], exp_y, label_set_name)
                self.assertEqual(lbl["font"], "10px 'JetBrains Mono',monospace", label_set_name)
                # Label right edge (using 6px/char mock width) must clear xLeft=58
                self.assertLessEqual(lbl["x"] + len(txt) * 6, 58, label_set_name)

        for cyan_key in ("cyan", "fbCyan"):
            self.assertEqual(len(res[cyan_key]), 1, cyan_key)
            self.assertEqual(res[cyan_key][0]["font"], "11px 'JetBrains Mono',monospace", cyan_key)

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


if __name__ == "__main__":
    unittest.main()
