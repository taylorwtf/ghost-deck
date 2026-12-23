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
    sig_block = _extract_js_block(html, "function drawSigLab(refill){", 'setInterval(function(){if(!document.hidden&&VIEW==="pres")')
    return "\n".join([
        "var window = { HISTS: {}, INS: { contacts: {} } };",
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
        "    clearRect: function(x,y,w,h){ ops.push({op:'clearRect', x:x, y:y, w:w, h:h}); },",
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
        "var opsByCanvas = { spk: [], phyBig: [], dwC: [], sigC: [] };",
        "var dims = { spk: [524, 132], phyBig: [820, 230], dwC: [860, 160], sigC: [1816, 260] };",
        "var nodes = {};",
        "function $(id) {",
        "  if (!nodes[id]) {",
        "    var d = dims[id] || [0, 0];",
        "    var ops = opsByCanvas[id] || [];",
        "    var ctx = makeCtx(ops);",
        "    nodes[id] = { id: id, width: d[0], height: d[1], value: '', options: [], selectedIndex: 0, innerHTML: '', textContent: '', getContext: function(){ return ctx; } };",
        "  }",
        "  return nodes[id];",
        "}",
        ts_block,
        spark_block,
        lte_block,
        dw_block,
        sig_block,
    ])


class TestCanvasTimeSeriesRenderer(unittest.TestCase):
    def test_strict_es5_syntax_in_tschart_and_charts(self):
        html = _read_index_html()
        blocks = [
            _extract_js_block(html, "var TSChart=(function(){", "function fit(){}"),
            _extract_js_block(html, "function spark(){", "function timeline(cons,alerts){"),
            _extract_js_block(html, "function renderLte(){", "function renderAlerts(){"),
            _extract_js_block(html, "function drawDW(){", "function closeDrawer(){"),
            _extract_js_block(html, "function drawSigLab(refill){", 'setInterval(function(){if(!document.hidden&&VIEW==="pres")'),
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

    def test_draw_siglab_non_overlapping_axes_gap_breaks_and_isolated_dot(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  var k = 'w:aa:bb:cc:dd:ee:01';
  window.INS = { contacts: {} };
  window.INS.contacts[k] = { label: 'LAB-AP' };
  // 24h span with a >1800s gap, an isolated single point, and another >1800s gap
  window.HISTS = {};
  window.HISTS[k] = [
    [nowS - 86400, -88],
    [nowS - 86100, -82],
    [nowS - 50000, -64],
    [nowS - 1000, -70],
    [nowS, -60]
  ];
  var sel = $('sigSel');
  sel.value = k;
  sel.options = [{ value: '' }, { value: k }];
  opsByCanvas.sigC.length = 0;
  drawSigLab(false);
  var ops = opsByCanvas.sigC;
  var stroke = ops.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var dots = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#2dccd3' && o.w === 2 && o.h === 2; });
  var gridRects = ops.filter(function(o){ return o.op === 'fillRect' && o.fillStyle === '#1a2234'; });
  var texts = ops.filter(function(o){ return o.op === 'fillText'; });
  var yLabels = texts.filter(function(o){ return o.x < 68; });
  var xLabels = texts.filter(function(o){ return o.y >= 250; });
  console.log(JSON.stringify({
    path: stroke ? stroke.path : [],
    dotCount: dots.length,
    gridRectCount: gridRects.length,
    yLabels: yLabels,
    xLabels: xLabels,
    meta: $('sigMeta').textContent
  }));
})();
"""
        res = _run_node(script)
        path = res["path"]
        self.assertEqual(len(path), 5)
        # Segment 1: M, L; Gap > 1800s -> isolated point M; Gap > 1800s -> Segment 3: M, L
        self.assertEqual([p[0] for p in path], ["M", "L", "M", "M", "L"])
        # Isolated point rendered as 2x2 dot
        self.assertEqual(res["dotCount"], 1)
        # Gridlines rendered
        self.assertGreaterEqual(res["gridRectCount"], 3)
        # Y-axis labels inside left gutter (x < 68, right edge < 68) and above X-axis baseline (y < 250)
        self.assertEqual(len(res["yLabels"]), 3)
        for yl in res["yLabels"]:
            self.assertLess(yl["x"], 68)
            self.assertLess(yl["x"] + len(yl["txt"]) * 6, 68)
            self.assertLess(yl["y"], 250)
        # X-axis labels start at or after xLeft=68 on y=H-6=254
        self.assertGreaterEqual(len(res["xLabels"]), 5)
        for xl in res["xLabels"]:
            self.assertGreaterEqual(xl["x"], 68)
            self.assertEqual(xl["y"], 254)
        self.assertIn("NOW", [xl["txt"] for xl in res["xLabels"]])
        self.assertIn("LAB-AP", res["meta"])
        self.assertIn("5 samples", res["meta"])
        self.assertIn("-88..-60dBm", res["meta"])

    def test_draw_siglab_filters_null_nan_invalid_ts_and_handles_flat_and_empty(self):
        script = _build_replay_prefix() + """
(function() {
  var nowS = Math.floor(NOW / 1000);
  var k1 = 'w:11:22:33:44:55:01';
  var k2 = 'w:11:22:33:44:55:02';
  var k3 = 'w:11:22:33:44:55:03';
  window.INS = { contacts: {} };
  window.INS.contacts[k1] = { label: 'NOISY' };
  window.INS.contacts[k2] = { label: 'FLAT' };
  window.INS.contacts[k3] = { label: 'BADTS' };
  window.HISTS = {};
  window.HISTS[k1] = [
    [nowS - 300, -80],
    [nowS - 240, null],
    [nowS - 180, NaN],
    ['bad', -50],
    [nowS - 120, -72],
    [nowS - 60, -68]
  ];
  window.HISTS[k2] = [
    [nowS - 120, -75],
    [nowS - 60, -75],
    [nowS, -75]
  ];
  window.HISTS[k3] = [
    [null, -70],
    [NaN, -65],
    [nowS, null]
  ];

  var sel = $('sigSel');
  sel.options = [{ value: '' }, { value: k1 }, { value: k2 }, { value: k3 }];

  // 1. Null/NaN/invalid timestamp filtering
  sel.value = k1;
  opsByCanvas.sigC.length = 0;
  drawSigLab(false);
  var s1 = opsByCanvas.sigC.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var m1 = $('sigMeta').textContent;

  // 2. Flat series (rmin === rmax)
  sel.value = k2;
  opsByCanvas.sigC.length = 0;
  drawSigLab(false);
  var s2 = opsByCanvas.sigC.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; })[0];
  var y2 = opsByCanvas.sigC.filter(function(o){ return o.op === 'fillText' && o.x < 68; }).map(function(o){ return o.txt; });
  var m2 = $('sigMeta').textContent;

  // 3. Invalid timestamps / <2 valid samples (must not throw RangeError)
  sel.value = k3;
  opsByCanvas.sigC.length = 0;
  drawSigLab(false);
  var s3 = opsByCanvas.sigC.filter(function(o){ return o.op === 'stroke' && o.strokeStyle === '#2dccd3'; });
  var t3 = opsByCanvas.sigC.filter(function(o){ return o.op === 'fillText'; }).map(function(o){ return o.txt; });
  var m3 = $('sigMeta').textContent;

  console.log(JSON.stringify({
    p1: s1 ? s1.path : [],
    p1HasNaN: s1 ? s1.path.some(function(p){ return isNaN(p[1]) || isNaN(p[2]); }) : false,
    m1: m1,
    p2: s2 ? s2.path : [],
    y2: y2,
    m2: m2,
    s3Len: s3.length,
    t3: t3,
    m3: m3
  }));
})();
"""
        res = _run_node(script)
        # 1. Only 3 valid samples plotted; null/NaN breaks segment cleanly
        self.assertEqual(len(res["p1"]), 3)
        self.assertEqual([p[0] for p in res["p1"]], ["M", "M", "L"])
        self.assertFalse(res["p1HasNaN"])
        self.assertIn("3 samples", res["m1"])
        self.assertIn("-80..-68dBm", res["m1"])
        self.assertNotIn("null", res["m1"])

        # 2. Flat series expands Y-axis around -75 dBm (-70..-80 dBm) and plots along midline
        self.assertEqual(len(res["p2"]), 3)
        self.assertIn("-70 dBm", res["y2"])
        self.assertIn("-75 dBm", res["y2"])
        self.assertIn("-80 dBm", res["y2"])
        self.assertIn("-75..-75dBm", res["m2"])

        # 3. Empty/invalid timestamps do not throw, render empty state text, and update #sigMeta
        self.assertEqual(res["s3Len"], 0)
        self.assertTrue(any("NO RSSI SERIES" in t for t in res["t3"]))
        self.assertIn("no series", res["m3"])


if __name__ == "__main__":
    unittest.main()
