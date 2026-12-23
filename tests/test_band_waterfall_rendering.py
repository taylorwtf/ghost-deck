#!/usr/bin/env python3
"""Automated Node canvas replay and strict-ES5 tests for A11Y.rssiTier and drawFx2 Band Waterfall."""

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
    a11y_block = _extract_js_block(html, "var A11Y=(function(){", "function midMac(")
    fx2_block = _extract_js_block(html, "function drawFx2(){", "var _hudOccSlots=null;")
    return "\n".join([
        "var NOW = 1766000000000;",
        "var NOW_S = NOW / 1000;",
        "var M = { wifi: [] };",
        "var HISTS = {};",
        "function esc(s){ return String(s == null ? '-' : s); }",
        "function makeCtx(ops) {",
        "  var curPath = [];",
        "  return {",
        "    fillStyle: '', strokeStyle: '', lineWidth: 1, font: '', textAlign: '', textBaseline: '',",
        "    fillRect: function(x,y,w,h){ ops.push({op:'fillRect', fillStyle:this.fillStyle, x:x, y:y, w:w, h:h}); },",
        "    strokeRect: function(x,y,w,h){ ops.push({op:'strokeRect', strokeStyle:this.strokeStyle, x:x, y:y, w:w, h:h}); },",
        "    fillText: function(t,x,y){ ops.push({op:'fillText', fillStyle:this.fillStyle, font:this.font, txt:String(t), x:x, y:y}); },",
        "    createPattern: function(){ return null; },",
        "    beginPath: function(){ curPath = []; },",
        "    moveTo: function(x,y){ curPath.push(['M', x, y]); },",
        "    lineTo: function(x,y){ curPath.push(['L', x, y]); },",
        "    stroke: function(){ ops.push({op:'stroke', strokeStyle:this.strokeStyle, lineWidth:this.lineWidth, path:curPath.slice()}); }",
        "  };",
        "}",
        "var document = {",
        "  createElement: function() {",
        "    return { width: 8, height: 8, getContext: function(){ return makeCtx([]); } };",
        "  }",
        "};",
        "var opsByCanvas = { wf: [], heat: [] };",
        "var dims = { wf: [1660, 300], heat: [1660, 160] };",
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
        a11y_block,
        fx2_block,
    ])


def _wf_bar_ops(ops):
    """Return waterfall bar fillRect ops (excluding full-canvas background and top axis header)."""
    return [
        op for op in ops
        if op["op"] == "fillRect" and not (op["x"] == 0 and op["y"] == 0 and op["w"] == 1660)
    ]


class TestBandWaterfallRendering(unittest.TestCase):
    def test_strict_es5_syntax_in_a11y_and_drawfx2(self):
        html = _read_index_html()
        blocks = [
            _extract_js_block(html, "var A11Y=(function(){", "function midMac("),
            _extract_js_block(html, "function drawFx2(){", "var _hudOccSlots=null;"),
        ]
        for blk in blocks:
            self.assertNotIn("=>", blk)
            self.assertNotIn("`", blk)
            self.assertNotIn("...", blk)
            self.assertNotIn("Number.isFinite", blk)
            self.assertNotRegex(blk, r"\b(let|const)\b")

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)
        node = shutil.which("node")
        if node:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                check = subprocess.run(
                    [node, "--check"],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    check.returncode,
                    0,
                    f"Inline <script> #{idx} failed node --check:\n{check.stderr}",
                )

    def test_rssi_tier_rejects_non_finite_and_preserves_thresholds(self):
        script = _build_replay_prefix() + """
        var out = {
          nullVal: A11Y.rssiTier(null),
          undefVal: A11Y.rssiTier(undefined),
          nanVal: A11Y.rssiTier(NaN),
          posInf: A11Y.rssiTier(Infinity),
          negInf: A11Y.rssiTier(-Infinity),
          strNum: A11Y.rssiTier("-40"),
          emptyStr: A11Y.rssiTier(""),
          objVal: A11Y.rssiTier({}),
          t4: A11Y.rssiTier(-45),
          t3Edge: A11Y.rssiTier(-55),
          t3Mid: A11Y.rssiTier(-65),
          t2Edge: A11Y.rssiTier(-70),
          t2Mid: A11Y.rssiTier(-80),
          t1Edge: A11Y.rssiTier(-85),
          t1Low: A11Y.rssiTier(-95)
        };
        console.log(JSON.stringify(out));
        """
        res = _run_node(script)
        for bad_key in ("nullVal", "undefVal", "nanVal", "posInf", "negInf", "strNum", "emptyStr", "objVal"):
            self.assertIsNone(res[bad_key], f"Expected null tier for {bad_key}")

        self.assertEqual(res["t4"]["code"], "T4")
        self.assertEqual(res["t3Edge"]["code"], "T3")
        self.assertEqual(res["t3Mid"]["code"], "T3")
        self.assertEqual(res["t2Edge"]["code"], "T2")
        self.assertEqual(res["t2Mid"]["code"], "T2")
        self.assertEqual(res["t1Edge"]["code"], "T1")
        self.assertEqual(res["t1Low"]["code"], "T1")

    def test_stale_and_future_aps_do_not_draw_now_bar(self):
        script = _build_replay_prefix() + """
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", mhz: 2412, rssi: -42, last: NOW_S - 3600 },
          { bssid: "aa:bb:cc:dd:ee:02", mhz: 2437, rssi: -48, last: NOW_S - 7200 },
          { bssid: "aa:bb:cc:dd:ee:03", mhz: 2462, rssi: -40, last: NOW_S + 30 },
          { bssid: "aa:bb:cc:dd:ee:04", mhz: 5180, rssi: -50, last: null }
        ];
        HISTS = {};
        drawFx2();
        console.log(JSON.stringify({ wf: opsByCanvas.wf }));
        """
        res = _run_node(script)
        bars = _wf_bar_ops(res["wf"])
        self.assertEqual(bars, [], f"Expected no bars for stale/future/null-last APs, got: {bars}")

    def test_minute_bucket_placement_from_last_timestamp(self):
        script = _build_replay_prefix() + """
        M.wifi = [
          { bssid: "11:22:33:44:55:01", mhz: 2412, rssi: -62, last: NOW_S - 15 },
          { bssid: "11:22:33:44:55:02", mhz: 5180, rssi: -48, last: NOW_S - (12.4 * 60) }
        ];
        HISTS = {};
        drawFx2();
        console.log(JSON.stringify({ wf: opsByCanvas.wf }));
        """
        res = _run_node(script)
        bars = _wf_bar_ops(res["wf"])
        W = 1660
        step = W / 60.0
        bw = max(1, int(-(-step // 1)) - 1)  # Math.ceil(step) - 1 = 27
        expected_x_mn0 = round(W - bw - 0 * step)
        expected_x_mn12 = round(W - bw - 12 * step)

        # Row 0 (2412 MHz, T3, mn=0): 1 bar rect, no white peak cap
        row0_bars = [b for b in bars if b["x"] == expected_x_mn0]
        self.assertEqual(len(row0_bars), 1)
        self.assertEqual(row0_bars[0]["fillStyle"], "#0a8a8e")

        # Row 1 (5180 MHz, T4, mn=12): 1 T4 bar + 1 white peak cap at mn=12, none at mn=0
        row1_bars = [b for b in bars if b["x"] == expected_x_mn12]
        self.assertEqual(len(row1_bars), 2)
        fills = {b["fillStyle"] for b in row1_bars}
        self.assertEqual(fills, {"#00d8b0", "#ffffff"})
        self.assertEqual(len(bars), 3)

    def test_null_and_non_finite_rssi_skipped_in_wifi_and_hists(self):
        script = _build_replay_prefix() + """
        M.wifi = [
          { bssid: "de:ad:be:ef:00:01", mhz: 2412, rssi: null, last: NOW_S - 5 },
          { bssid: "de:ad:be:ef:00:02", mhz: 2437, rssi: NaN, last: NOW_S - 10 },
          { bssid: "de:ad:be:ef:00:03", mhz: 2462, rssi: Infinity, last: NOW_S - 10 }
        ];
        HISTS = {
          "w:de:ad:be:ef:00:01": [
            [NOW_S - 120, null],
            [NOW_S - 180, NaN],
            [NOW_S - 240, -75],
            [NOW_S - 300, undefined]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ wf: opsByCanvas.wf }));
        """
        res = _run_node(script)
        bars = _wf_bar_ops(res["wf"])

        # Only the single valid HISTS point at 4 minutes ago (-75 dBm -> T2 #28605e) should draw
        W = 1660
        step = W / 60.0
        bw = max(1, int(-(-step // 1)) - 1)
        expected_x_mn4 = round(W - bw - 4 * step)

        self.assertEqual(len(bars), 1, f"Expected exactly 1 valid bar, got: {bars}")
        self.assertEqual(bars[0]["x"], expected_x_mn4)
        self.assertEqual(bars[0]["fillStyle"], "#28605e")
        # Ensure no white peak cap was drawn for any null/NaN/Infinity reading
        self.assertFalse(any(b["fillStyle"] == "#ffffff" for b in bars))


if __name__ == "__main__":
    unittest.main()
