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


def _run_node(script_body, env=None):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    proc = subprocess.run(
        [node],
        input=script_body,
        capture_output=True,
        text=True,
        timeout=15,
        env=run_env,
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
        "    fillText: function(t,x,y){ ops.push({op:'fillText', fillStyle:this.fillStyle, font:this.font, textAlign:this.textAlign, textBaseline:this.textBaseline, txt:String(t), x:x, y:y}); },",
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
    """Return waterfall bar fillRect ops (excluding full-canvas background, top axis header, and left label gutter)."""
    return [
        op for op in ops
        if op["op"] == "fillRect"
        and not (op["x"] == 0 and op["y"] == 0 and op["w"] == 1660)
        and not (op["x"] == 0 and op["y"] == 18 and op["fillStyle"] == "#05080f")
    ]


class TestBandWaterfallRendering(unittest.TestCase):
    def test_strict_es5_syntax_in_a11y_and_drawfx2(self):
        html = _read_index_html()
        blocks = [
            _extract_js_block(html, "var A11Y=(function(){", "function midMac("),
            _extract_js_block(html, "function renderFx(){", "var FXLOADED=false"),
            _extract_js_block(html, "function drawFx2(){", "var _hudOccSlots=null;"),
        ]
        for blk in blocks:
            self.assertNotIn("=>", blk)
            self.assertNotIn("`", blk)
            self.assertNotIn("...", blk)
            self.assertNotIn("Number.isFinite", blk)
            self.assertNotIn("padStart", blk)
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
        wf_lab_w = 192
        plot_w = W - wf_lab_w
        step = plot_w / 60.0
        bw = max(1, int(-(-step // 1)) - 1)  # Math.ceil(step) - 1 = 24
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
        wf_lab_w = 192
        plot_w = W - wf_lab_w
        step = plot_w / 60.0
        bw = max(1, int(-(-step // 1)) - 1)
        expected_x_mn4 = round(W - bw - 4 * step)

        self.assertEqual(len(bars), 1, f"Expected exactly 1 valid bar, got: {bars}")
        self.assertEqual(bars[0]["x"], expected_x_mn4)
        self.assertEqual(bars[0]["fillStyle"], "#28605e")
        # Ensure no white peak cap was drawn for any null/NaN/Infinity reading
        self.assertFalse(any(b["fillStyle"] == "#ffffff" for b in bars))

    def test_heat_hour_headers_and_row_offsets(self):
        script = _build_replay_prefix() + """
        HISTS = {};
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res = _run_node(script)
        ops = res["heat"]

        # Top header bar fillRect (0, 0, 1660, 17) and separator line at y=17.5
        hdr_bg = [
            op for op in ops
            if op["op"] == "fillRect"
            and op["fillStyle"] == "#05080f"
            and op["x"] == 0 and op["y"] == 0 and op["w"] == 1660 and op["h"] == 17
        ]
        self.assertEqual(len(hdr_bg), 1, f"Expected header bar background rect, got: {hdr_bg}")

        hdr_sep = [
            op for op in ops
            if op["op"] == "stroke"
            and op["strokeStyle"] == "#1a2234"
            and op["path"] == [["M", 0, 17.5], ["L", 1660, 17.5]]
        ]
        self.assertEqual(len(hdr_sep), 1, f"Expected header separator stroke, got: {hdr_sep}")

        texts = [op for op in ops if op["op"] == "fillText"]
        # Gutter header "DAY / HR"
        gutter = [t for t in texts if t["txt"] == "DAY / HR"]
        self.assertEqual(len(gutter), 1)
        self.assertEqual(gutter[0]["textAlign"], "left")
        self.assertEqual(gutter[0]["x"], 6)
        self.assertAlmostEqual(gutter[0]["y"], 9.0, places=3)

        # 24 two-digit centered hour headers 00..23
        lab_w = 58
        cw = (1660 - lab_w) / 24.0
        for hr in range(24):
            label = f"{hr:02d}"
            matches = [t for t in texts if t["txt"] == label and abs(t["y"] - 9.0) < 0.01]
            self.assertEqual(len(matches), 1, f"Missing hour header {label}")
            self.assertEqual(matches[0]["textAlign"], "center")
            self.assertAlmostEqual(matches[0]["x"], lab_w + hr * cw + cw * 0.5, places=3)

        # 7 day row labels offset below topPad=18 with chh=(160-18)/7
        chh = (160 - 18) / 7.0
        expected_days = ["TODAY", "-1D", "-2D", "-3D", "-4D", "-5D", "-6D"]
        for dd2, day_lbl in enumerate(expected_days):
            matches = [t for t in texts if t["txt"] == day_lbl]
            self.assertEqual(len(matches), 1, f"Missing day label {day_lbl}")
            self.assertAlmostEqual(matches[0]["y"], 18 + dd2 * chh + chh * 0.5, places=3)

    def test_heat_calendar_day_boundaries_10h_and_15h(self):
        # Case A (10-hour boundary): NOW is 2026-06-15 08:00 local; 4 detections at 2026-06-14 22:00 local
        # Elapsed age is 10h (<12h), but calendar day is -1D, hour 22.
        script_a = _build_replay_prefix() + """
        var nowLocal = new Date(2026, 5, 15, 8, 0, 0);
        NOW = nowLocal.getTime();
        var prev22 = new Date(2026, 5, 14, 22, 15, 0).getTime() / 1000;
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [
            [prev22, -60],
            [prev22 + 10, -61],
            [prev22 + 20, -62],
            [prev22 + 30, -63]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_a = _run_node(script_a, env={"TZ": "America/Los_Angeles"})
        lab_w = 58
        cw = (1660 - lab_w) / 24.0
        chh = (160 - 18) / 7.0

        cell_texts_a = [
            op for op in res_a["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(cell_texts_a), 1, f"Expected 1 populated cell, got: {cell_texts_a}")
        self.assertEqual(cell_texts_a[0]["txt"], "4")
        self.assertAlmostEqual(cell_texts_a[0]["x"], lab_w + 22 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(cell_texts_a[0]["y"], 18 + 1 * chh + chh * 0.5 + 0.5, places=3)

        # Case B (15-hour boundary): NOW is 2026-06-15 16:00 local; 3 detections at 2026-06-15 01:00 local
        # Elapsed age is 15h (>12h), but calendar day is TODAY (row 0), hour 01.
        script_b = _build_replay_prefix() + """
        var nowLocal = new Date(2026, 5, 15, 16, 0, 0);
        NOW = nowLocal.getTime();
        var today01 = new Date(2026, 5, 15, 1, 10, 0).getTime() / 1000;
        HISTS = {
          "w:aa:bb:cc:dd:ee:02": [
            [today01, -65],
            [today01 + 15, -66],
            [today01 + 30, -67]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_b = _run_node(script_b, env={"TZ": "America/Los_Angeles"})
        cell_texts_b = [
            op for op in res_b["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(cell_texts_b), 1, f"Expected 1 populated cell, got: {cell_texts_b}")
        self.assertEqual(cell_texts_b[0]["txt"], "3")
        self.assertAlmostEqual(cell_texts_b[0]["x"], lab_w + 1 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(cell_texts_b[0]["y"], 18 + 0 * chh + chh * 0.5 + 0.5, places=3)

    def test_heat_dst_transitions_spring_forward_and_fall_back(self):
        lab_w = 58
        cw = (1660 - lab_w) / 24.0
        chh = (160 - 18) / 7.0

        # Fall-back 25-hour day in America/Los_Angeles: 2026-11-01
        # 2026-11-01 00:30 PDT is exactly 24h (86400s) before 2026-11-01 23:30 PST,
        # yet it is still TODAY (row 0, col 00).
        # 2026-10-31 23:30 PDT is 25h before, and must land in -1D (row 1, col 23).
        script_fall = _build_replay_prefix() + """
        NOW = new Date(2026, 10, 1, 23, 30, 0).getTime();
        var todayEarly = new Date(2026, 10, 1, 0, 30, 0).getTime() / 1000;
        var prevLate = new Date(2026, 9, 31, 23, 30, 0).getTime() / 1000;
        HISTS = {
          "w:dst:fall": [
            [todayEarly, -55],
            [todayEarly + 5, -56],
            [prevLate, -58]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_fall = _run_node(script_fall, env={"TZ": "America/Los_Angeles"})
        cells_fall = [
            op for op in res_fall["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(cells_fall), 2, f"Expected 2 populated cells on fall-back day, got: {cells_fall}")
        c_today = [c for c in cells_fall if c["txt"] == "2"][0]
        c_prev = [c for c in cells_fall if c["txt"] == "1"][0]
        self.assertAlmostEqual(c_today["x"], lab_w + 0 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(c_today["y"], 18 + 0 * chh + chh * 0.5 + 0.5, places=3)
        self.assertAlmostEqual(c_prev["x"], lab_w + 23 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(c_prev["y"], 18 + 1 * chh + chh * 0.5 + 0.5, places=3)

        # Spring-forward 23-hour day in America/Los_Angeles: 2026-03-08
        # 2026-03-07 22:00 PST is 21h before 2026-03-08 20:00 PDT -> -1D, col 22.
        # 2026-03-08 01:30 PST is 17.5h before 2026-03-08 20:00 PDT -> TODAY, col 01.
        script_spring = _build_replay_prefix() + """
        NOW = new Date(2026, 2, 8, 20, 0, 0).getTime();
        var springToday = new Date(2026, 2, 8, 1, 30, 0).getTime() / 1000;
        var springPrev = new Date(2026, 2, 7, 22, 0, 0).getTime() / 1000;
        HISTS = {
          "w:dst:spring": [
            [springToday, -55],
            [springToday + 5, -56],
            [springToday + 10, -57],
            [springPrev, -58]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_spring = _run_node(script_spring, env={"TZ": "America/Los_Angeles"})
        cells_spring = [
            op for op in res_spring["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(cells_spring), 2, f"Expected 2 populated cells on spring-forward day, got: {cells_spring}")
        c_st = [c for c in cells_spring if c["txt"] == "3"][0]
        c_sp = [c for c in cells_spring if c["txt"] == "1"][0]
        self.assertAlmostEqual(c_st["x"], lab_w + 1 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(c_st["y"], 18 + 0 * chh + chh * 0.5 + 0.5, places=3)
        self.assertAlmostEqual(c_sp["x"], lab_w + 22 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(c_sp["y"], 18 + 1 * chh + chh * 0.5 + 0.5, places=3)

    def test_heat_skips_non_finite_future_and_old_timestamps(self):
        script = _build_replay_prefix() + """
        NOW = new Date(2026, 5, 15, 12, 0, 0).getTime();
        var nowS = NOW / 1000;
        var sevenDaysAgo = new Date(2026, 5, 8, 12, 0, 0).getTime() / 1000;
        HISTS = {
          "w:bad:samples": [
            [NaN, -50],
            [Infinity, -50],
            [-Infinity, -50],
            [null, -50],
            [undefined, -50],
            ["1781524800", -50],
            [nowS + 1, -50],
            [nowS + 86400, -50],
            [sevenDaysAgo, -50]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res = _run_node(script, env={"TZ": "UTC"})
        cell_texts = [
            op for op in res["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        numeric_cells = [t for t in cell_texts if "STANDBY" not in t["txt"]]
        standby_texts = [t for t in cell_texts if "STANDBY" in t["txt"]]
        self.assertEqual(numeric_cells, [], f"Expected zero populated cells for invalid/future/old samples, got: {numeric_cells}")
        self.assertEqual(len(standby_texts), 1, f"Expected STANDBY notice when all 168 cells are zero, got: {cell_texts}")

    def test_cold_entry_empty_state_and_live_mutation_via_render_fx(self):
        html = _read_index_html()
        render_fx_block = _extract_js_block(html, "function renderFx(){", "var FXLOADED=false")
        script = _build_replay_prefix() + "\n" + render_fx_block + """
        var FXLOADED = false;
        var FXEXPORTS_ERR = "";
        var FXEXPORTS_INFLIGHT = false;
        var loadExportsCalls = 0;
        function loadExports() { loadExportsCalls++; FXEXPORTS_INFLIGHT = true; }

        // 1. Cold entry before M arrives: empty measured state, no crash, legends + headers drawn
        M = null;
        HISTS = { "w:aa:bb:cc:dd:ee:01": [[NOW_S - 60, -52]] };
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        drawFx2();
        var coldWf = opsByCanvas.wf.slice();
        var coldHeat = opsByCanvas.heat.slice();

        // 2. First telemetry M arrives -> renderFx() paints both canvases even while !FXLOADED
        M = {
          state: {},
          wifi: [{ bssid: "aa:bb:cc:dd:ee:01", mhz: 2412, rssi: -48, last: NOW_S - 10 }]
        };
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        renderFx();
        var liveWf = opsByCanvas.wf.slice();
        var liveHeat = opsByCanvas.heat.slice();

        // 3. Clearing M.wifi and HISTS while on FX tab -> renderFx() repaints empty state even when exports errored
        FXEXPORTS_ERR = "EXPORTS TEMPORARILY UNAVAILABLE";
        M.wifi = [];
        HISTS = {};
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        renderFx();
        var clearedWf = opsByCanvas.wf.slice();
        var clearedHeat = opsByCanvas.heat.slice();

        console.log(JSON.stringify({
          loadExportsCalls: loadExportsCalls,
          wfLegendLen: $("wfLegend").innerHTML.length,
          heatLegendLen: $("heatLegend").innerHTML.length,
          coldWf: coldWf,
          coldHeat: coldHeat,
          liveWf: liveWf,
          liveHeat: liveHeat,
          clearedWf: clearedWf,
          clearedHeat: clearedHeat
        }));
        """
        res = _run_node(script, env={"TZ": "UTC"})
        self.assertEqual(res["loadExportsCalls"], 1)
        self.assertGreater(res["wfLegendLen"], 0)
        self.assertGreater(res["heatLegendLen"], 0)

        # Cold entry: 0 bars, 0 populated numeric cells (STANDBY notice shown), axis headers still rendered
        self.assertEqual(_wf_bar_ops(res["coldWf"]), [])
        cold_cells = [
            op for op in res["coldHeat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center" and "STANDBY" not in op["txt"]
        ]
        self.assertEqual(cold_cells, [])
        self.assertTrue(any(op["op"] == "fillText" and "STANDBY" in op["txt"] for op in res["coldHeat"]))
        self.assertTrue(any(op["op"] == "fillText" and op["txt"] == "NOW" for op in res["coldWf"]))
        self.assertTrue(any(op["op"] == "fillText" and op["txt"] == "TODAY" for op in res["coldHeat"]))

        # After M arrives: non-empty bars and populated heatmap cell
        self.assertGreater(len(_wf_bar_ops(res["liveWf"])), 0)
        live_cells = [
            op for op in res["liveHeat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(live_cells), 1)
        self.assertEqual(live_cells[0]["txt"], "1")

        # After clearing M.wifi and HISTS: back to empty measured state (STANDBY notice shown)
        self.assertEqual(_wf_bar_ops(res["clearedWf"]), [])
        cleared_cells = [
            op for op in res["clearedHeat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center" and "STANDBY" not in op["txt"]
        ]
        self.assertEqual(cleared_cells, [])
        self.assertTrue(any(op["op"] == "fillText" and "STANDBY" in op["txt"] for op in res["clearedHeat"]))

    def test_set_view_fx_avoids_duplicate_draw_when_m_is_ready(self):
        html = _read_index_html()
        render_active_block = _extract_js_block(html, "function renderActiveView(){", "function renderHud(){")
        render_fx_block = _extract_js_block(html, "function renderFx(){", "var FXLOADED=false")
        set_view_block = _extract_js_block(html, "function setView(v){", "function connect(){")
        script = "\n".join([
            "var VIEW = 'hud';",
            "var M = { state: {}, wifi: [] };",
            "var DIRTY = { hud: false, wifi: true, lte: true, alr: true, fx: true };",
            "var FXLOADED = true, FXEXPORTS = [], FXEXPORTS_TOTAL = 0, FXEXPORTS_RETURNED = 0, FXEXPORTS_ERR = '', FXEXPORTS_INFLIGHT = false;",
            "var HUD_WF_TS = 0, HUD_WF_DIRTY = false, HUD_HOVER = null;",
            "var drawCalls = 0;",
            "function drawFx2() { drawCalls++; }",
            "function drawVault() {}",
            "function loadExports() {}",
            "function _isStale() { return false; }",
            "function refreshStaleEndpoints() {}",
            "function esc(s) { return String(s == null ? '' : s); }",
            "var els = { fxLegend: { innerHTML: '' }, exportsList: { innerHTML: '' }, tabs: { scrollWidth: 0, clientWidth: 0, scrollLeft: 0 } };",
            "function $(id) { return els[id] || null; }",
            "var document = { hidden: false, querySelectorAll: function() { return []; } };",
            render_active_block,
            render_fx_block,
            set_view_block,
            "setView('fx');",
            "var drawsWithM = drawCalls;",
            "drawCalls = 0;",
            "M = null;",
            "DIRTY.fx = true;",
            "setView('fx');",
            "var drawsWithoutM = drawCalls;",
            "console.log(JSON.stringify({ drawsWithM: drawsWithM, drawsWithoutM: drawsWithoutM }));",
        ])
        res = _run_node(script)
        self.assertEqual(res["drawsWithM"], 1, f"Expected single drawFx2 via renderActiveView->renderFx, got {res}")
        self.assertEqual(res["drawsWithoutM"], 1, f"Expected single drawFx2 on cold entry when M is null, got {res}")

    def test_time_machine_replay_and_live_restore(self):
        html = _read_index_html()
        ref_time_block = _extract_js_block(html, "function refTimeS(){", "function agoAt(")
        script = _build_replay_prefix() + "\n" + ref_time_block + """
        // Anchor NOW to 2026-06-15 15:30:00 UTC; replay cursor 3 hours earlier (12:30:00 UTC)
        NOW = Date.UTC(2026, 5, 15, 15, 30, 0);
        var nowS = NOW / 1000;
        var replayT = nowS - 10800; // 12:30:00 UTC

        M = {
          wifi: [
            { bssid: "aa:bb:cc:dd:ee:01", mhz: 2412, rssi: -45, last: nowS - 15 }
          ]
        };
        // Live HISTS has a recent sample at 15:25 UTC
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [
            [nowS - 300, -45]
          ]
        };
        // TM_HISTS has a historical sample 5m before replayT (12:25 UTC) AND a newer sample after replayT (15:20 UTC)
        var TM_HISTS = {
          "w:aa:bb:cc:dd:ee:01": [
            [replayT - 300, -75],
            [nowS - 600, -42]
          ]
        };
        var TM = { on: true, t: replayT };

        // 1. Replay mode using TM_HISTS
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        drawFx2();
        var replayWf = opsByCanvas.wf.slice();
        var replayHeat = opsByCanvas.heat.slice();

        // 2. Replay mode falling back to HISTS when TM_HISTS is null
        TM_HISTS = null;
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [
            [replayT - 600, -62],
            [nowS - 300, -45]
          ]
        };
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        drawFx2();
        var fallbackWf = opsByCanvas.wf.slice();
        var fallbackHeat = opsByCanvas.heat.slice();

        // 3. Return to live mode
        TM.on = false;
        TM.t = 0;
        opsByCanvas.wf.length = 0;
        opsByCanvas.heat.length = 0;
        drawFx2();
        var liveWf = opsByCanvas.wf.slice();
        var liveHeat = opsByCanvas.heat.slice();

        console.log(JSON.stringify({
          replayWf: replayWf,
          replayHeat: replayHeat,
          fallbackWf: fallbackWf,
          fallbackHeat: fallbackHeat,
          liveWf: liveWf,
          liveHeat: liveHeat
        }));
        """
        res = _run_node(script, env={"TZ": "UTC"})

        W = 1660
        wf_lab_w = 192
        plot_w = W - wf_lab_w
        step = plot_w / 60.0
        bw = max(1, int(-(-step // 1)) - 1)
        lab_w = 58
        cw = (1660 - lab_w) / 24.0
        chh = (160 - 18) / 7.0

        # 1. Replay mode with TM_HISTS:
        # Only the replayT - 300 (-75 dBm -> T2 #28605e, mn=5) bar should appear;
        # live r.last (nowS - 15) and post-replay sample (nowS - 600) must be suppressed.
        replay_bars = _wf_bar_ops(res["replayWf"])
        self.assertEqual(len(replay_bars), 1, f"Expected 1 replay bar, got: {replay_bars}")
        self.assertEqual(replay_bars[0]["x"], round(W - bw - 5 * step))
        self.assertEqual(replay_bars[0]["fillStyle"], "#28605e")

        wf_replay_texts = [op["txt"] for op in res["replayWf"] if op["op"] == "fillText"]
        self.assertIn("REPLAY 12:30", wf_replay_texts)
        self.assertNotIn("NOW", wf_replay_texts)

        heat_replay_texts = [op["txt"] for op in res["replayHeat"] if op["op"] == "fillText"]
        self.assertIn("REPLAY", heat_replay_texts)
        self.assertNotIn("TODAY", heat_replay_texts)

        # Heatmap should only count the 12:25 sample (row 0, hour 12), excluding 15:20
        replay_cells = [
            op for op in res["replayHeat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(replay_cells), 1, f"Expected 1 replay heat cell, got: {replay_cells}")
        self.assertEqual(replay_cells[0]["txt"], "1")
        self.assertAlmostEqual(replay_cells[0]["x"], lab_w + 12 * cw + cw * 0.5, places=3)
        self.assertAlmostEqual(replay_cells[0]["y"], 18 + 0 * chh + chh * 0.5 + 0.5, places=3)

        # 2. Replay fallback to HISTS when TM_HISTS is null:
        # replayT - 600 (-62 dBm -> T3 #0a8a8e, mn=10) should draw; nowS - 300 suppressed.
        fallback_bars = _wf_bar_ops(res["fallbackWf"])
        self.assertEqual(len(fallback_bars), 1, f"Expected 1 fallback bar, got: {fallback_bars}")
        self.assertEqual(fallback_bars[0]["x"], round(W - bw - 10 * step))
        self.assertEqual(fallback_bars[0]["fillStyle"], "#0a8a8e")

        # 3. Live mode restored:
        # Labels return to NOW / TODAY, and live r.last (mn=0) + HISTS (mn=5) draw; replayT-600 is 190m old (out of 60m window)
        live_wf_texts = [op["txt"] for op in res["liveWf"] if op["op"] == "fillText"]
        self.assertIn("NOW", live_wf_texts)
        self.assertFalse(any(t.startswith("REPLAY") for t in live_wf_texts))

        live_heat_texts = [op["txt"] for op in res["liveHeat"] if op["op"] == "fillText"]
        self.assertIn("TODAY", live_heat_texts)
        self.assertNotIn("REPLAY", live_heat_texts)

        live_bars = _wf_bar_ops(res["liveWf"])
        xs = sorted({b["x"] for b in live_bars})
        self.assertEqual(xs, sorted([round(W - bw - 0 * step), round(W - bw - 5 * step)]))

        # Live heatmap counts both 12:20 and 15:25 samples on TODAY
        live_cells = [
            op for op in res["liveHeat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual(len(live_cells), 2, f"Expected 2 live heat cells, got: {live_cells}")

    def test_wf_hover_border_and_crosshair_drawn_after_all_rows(self):
        script = _build_replay_prefix() + """
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "Row0", mhz: 2412, rssi: -45, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "Row1", mhz: 2437, rssi: -60, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:03", ssid: "Row2", mhz: 2462, rssi: -75, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:04", ssid: "Row3", mhz: 5180, rssi: -50, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:05", ssid: "Row4", mhz: 5220, rssi: -68, last: NOW_S - 10 }
        ];
        HISTS = {};
        for (var r = 0; r < M.wifi.length; r++) {
          HISTS["w:" + M.wifi[r].bssid] = [
            [NOW_S - 10 * 60, -52 - r * 5],
            [NOW_S - 25 * 60, -48 - r * 4]
          ];
        }
        function runCase(hover) {
          _WF_HOVER = hover;
          opsByCanvas.wf.length = 0;
          opsByCanvas.heat.length = 0;
          drawFx2();
          return {
            ops: opsByCanvas.wf.slice(),
            hoverAfter: _WF_HOVER ? { idx: _WF_HOVER.idx, mn: _WF_HOVER.mn } : null,
            metaRows: _WF_META.rows.map(function(row){ return { y0: row.y0, y1: row.y1 }; }),
            rh: _WF_META.rh,
            topPad: _WF_META.topPad,
            H: _WF_META.H
          };
        }
        var out = {
          row0: runCase({ idx: 0, mn: 25 }),
          midRow: runCase({ idx: 2, mn: 25 }),
          lastRow: runCase({ idx: 4, mn: 25 }),
          gutter: runCase({ idx: 1, mn: -1 }),
          outOfBounds: runCase({ idx: 99, mn: 10 }),
          negativeIdx: runCase({ idx: -1, mn: 10 })
        };
        M.wifi = [];
        out.standby = runCase({ idx: 0, mn: 10 });
        console.log(JSON.stringify(out));
        """
        res = _run_node(script)

        for label, hover_idx in (("row0", 0), ("midRow", 2), ("lastRow", 4)):
            case = res[label]
            ops = case["ops"]
            row_y0 = case["metaRows"][hover_idx]["y0"]
            row_y1 = case["metaRows"][hover_idx]["y1"]

            divider_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "stroke" and op["strokeStyle"] == "#0d1320"
            ]
            bar_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "fillRect"
                and op["x"] >= 192
                and op["y"] >= case["topPad"]
                and op["fillStyle"] != "rgba(45,204,211,0.16)"
            ]
            hov_row_bar_idxs = [
                i for i in bar_idxs
                if row_y0 <= ops[i]["y"] < row_y1
            ]
            hov_fill_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "fillRect" and op["fillStyle"] == "rgba(45,204,211,0.16)"
            ]
            border_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "strokeRect" and op["strokeStyle"] == "rgba(45,204,211,0.65)"
            ]
            crosshair_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "stroke" and op["strokeStyle"] == "rgba(255,255,255,0.45)"
            ]
            header_bg_idxs = [
                i for i, op in enumerate(ops)
                if op["op"] == "fillRect"
                and op["fillStyle"] == "#05080f"
                and op["x"] == 0 and op["y"] == 0 and op["h"] == case["topPad"] - 1
            ]

            self.assertEqual(len(divider_idxs), 4, f"{label}: expected 4 row dividers")
            self.assertGreater(len(bar_idxs), 0, f"{label}: expected RSSI bars")
            self.assertGreater(len(hov_row_bar_idxs), 0, f"{label}: expected bars in hovered row")
            self.assertEqual(len(hov_fill_idxs), 1, f"{label}: expected 1 hover row fill")
            self.assertEqual(len(border_idxs), 1, f"{label}: expected 1 hover row border")
            self.assertEqual(len(crosshair_idxs), 1, f"{label}: expected 1 crosshair stroke")
            self.assertEqual(len(header_bg_idxs), 1, f"{label}: expected 1 top header bg")

            # Hover fill precedes hovered row's bars
            self.assertLess(hov_fill_idxs[0], min(hov_row_bar_idxs), f"{label}: hover fill must precede hovered row bars")

            # Both border and crosshair come after every row divider and every RSSI bar, and before top axis header
            last_row_paint = max(max(divider_idxs), max(bar_idxs))
            self.assertGreater(border_idxs[0], last_row_paint, f"{label}: hover border must be drawn after all rows/dividers/bars")
            self.assertGreater(crosshair_idxs[0], last_row_paint, f"{label}: crosshair must be drawn after all rows/dividers/bars")
            self.assertLess(border_idxs[0], header_bg_idxs[0], f"{label}: hover border must precede top header")
            self.assertLess(crosshair_idxs[0], header_bg_idxs[0], f"{label}: crosshair must precede top header")

            # Verify border geometry matches hovered row and crosshair spans topPad..H
            border_op = ops[border_idxs[0]]
            self.assertAlmostEqual(border_op["y"], row_y0 + 0.5, places=3)
            self.assertEqual(border_op["h"], max(1, case["rh"] - 1))
            crosshair_op = ops[crosshair_idxs[0]]
            self.assertEqual(crosshair_op["path"][0][2], case["topPad"])
            self.assertEqual(crosshair_op["path"][1][2], case["H"])

        # Left label gutter hover (_WF_HOVER.mn === -1): draws row border after all rows, no vertical crosshair
        gutter_ops = res["gutter"]["ops"]
        gutter_dividers = [i for i, op in enumerate(gutter_ops) if op["op"] == "stroke" and op["strokeStyle"] == "#0d1320"]
        gutter_bars = [
            i for i, op in enumerate(gutter_ops)
            if op["op"] == "fillRect" and op["x"] >= 192 and op["y"] >= res["gutter"]["topPad"]
            and op["fillStyle"] != "rgba(45,204,211,0.16)"
        ]
        gutter_borders = [i for i, op in enumerate(gutter_ops) if op["op"] == "strokeRect" and op["strokeStyle"] == "rgba(45,204,211,0.65)"]
        gutter_crosshairs = [i for i, op in enumerate(gutter_ops) if op["op"] == "stroke" and op["strokeStyle"] == "rgba(255,255,255,0.45)"]
        self.assertEqual(len(gutter_borders), 1)
        self.assertGreater(gutter_borders[0], max(max(gutter_dividers), max(gutter_bars)))
        self.assertEqual(gutter_crosshairs, [])

        # Out-of-bounds, negative idx, and standby states clear _WF_HOVER and draw no border or crosshair
        for empty_key in ("outOfBounds", "negativeIdx", "standby"):
            self.assertIsNone(res[empty_key]["hoverAfter"], f"{empty_key}: expected _WF_HOVER cleared")
            empty_ops = res[empty_key]["ops"]
            self.assertFalse(any(op["op"] == "strokeRect" and op["strokeStyle"] == "rgba(45,204,211,0.65)" for op in empty_ops))
            self.assertFalse(any(op["op"] == "stroke" and op["strokeStyle"] == "rgba(255,255,255,0.45)" for op in empty_ops))

    def test_rssi_tier_and_waterfall_reject_zero_and_le_neg200_sentinels(self):
        script = _build_replay_prefix() + """
        var tiers = {
          zero: A11Y.rssiTier(0),
          neg200: A11Y.rssiTier(-200),
          neg201: A11Y.rssiTier(-201),
          neg199: A11Y.rssiTier(-199)
        };
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "ZeroAP", mhz: 2412, rssi: 0, last: NOW_S - 5 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "FloorAP", mhz: 2437, rssi: -200, last: NOW_S - 10 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [[NOW_S - 60, 0], [NOW_S - 120, -200], [NOW_S - 180, -250]],
          "w:aa:bb:cc:dd:ee:02": [[NOW_S - 60, 0]]
        };
        _WF_HOVER = { idx: 0, mn: 0 };
        drawFx2();
        var readoutMn0 = $("wfReadout").textContent;
        _WF_HOVER = { idx: 0, mn: -1 };
        drawFx2();
        var readoutGutter = $("wfReadout").textContent;
        console.log(JSON.stringify({
          tiers: tiers,
          wf: opsByCanvas.wf,
          readoutMn0: readoutMn0,
          readoutGutter: readoutGutter,
          latestRssi0: _WF_META.rows[0].latestRssi,
          latestRssi1: _WF_META.rows[1].latestRssi
        }));
        """
        res = _run_node(script)
        self.assertIsNone(res["tiers"]["zero"])
        self.assertIsNone(res["tiers"]["neg200"])
        self.assertIsNone(res["tiers"]["neg201"])
        self.assertEqual(res["tiers"]["neg199"]["code"], "T1")

        bars = [
            op for op in _wf_bar_ops(res["wf"])
            if op["fillStyle"] != "rgba(45,204,211,0.16)"
        ]
        self.assertEqual(bars, [], f"Expected zero bars and zero peak caps for 0/-200 dBm sentinels, got: {bars}")
        self.assertIn("NO SIGNAL", res["readoutMn0"])
        self.assertIn("NO SIGNAL", res["readoutGutter"])
        self.assertIsNone(res["latestRssi0"])
        self.assertIsNone(res["latestRssi1"])

    def test_replay_projects_departed_emitters_and_omits_future_live_wifi(self):
        html = _read_index_html()
        ref_time_block = _extract_js_block(html, "function refTimeS(){", "function agoAt(")
        script = _build_replay_prefix() + "\n" + ref_time_block + """
        NOW = Date.UTC(2026, 5, 15, 15, 30, 0);
        var nowS = NOW / 1000;
        var replayT = nowS - 10800; // 12:30 UTC
        M = {
          wifi: [
            { bssid: "FF:FF:FF:FF:FF:01", ssid: "FutureLiveAP", mhz: 5180, rssi: -42, last: nowS - 5 },
            { bssid: "AA:BB:CC:DD:EE:02", ssid: "CorpWiFi", mhz: 2437, rssi: -42, last: nowS - 5 }
          ]
        };
        var origWifiSnapshot = JSON.stringify(M.wifi);
        var TM_HISTS = {
          "w:aa:bb:cc:dd:ee:02": [[replayT - 1200, -68], [replayT - 600, -72], [nowS - 60, -42]],
          "w:11:22:33:44:55:bb": [[replayT - 300, -60]],
          "w:11:22:33:44:55:aa": [[replayT - 900, -80]],
          "w:00:00:00:00:00:99": [[replayT - 120, 0], [replayT - 3600, -50], [replayT + 10, -45]],
          "c:42": [[replayT - 60, -85]]
        };
        var TM = { on: true, t: replayT };
        drawFx2();
        console.log(JSON.stringify({
          tmOn: _WF_META.tmOn,
          refS: _WF_META.refS,
          rows: _WF_META.rows.map(function(r) {
            return {
              bssid: r.bssid,
              bssidLo: r.bssidLo,
              ssid: r.ssid,
              mhz: r.mhz,
              rssi: r.rssi,
              latestRssi: r.latestRssi,
              label: r.label,
              buck: r.buck
            };
          }),
          wifiMutated: JSON.stringify(M.wifi) !== origWifiSnapshot
        }));
        """
        res = _run_node(script, env={"TZ": "UTC"})
        self.assertTrue(res["tmOn"])
        self.assertEqual(res["refS"], (1781537400 - 10800))
        self.assertFalse(res["wifiMutated"], "drawFx2() must not mutate M.wifi")

        rows = res["rows"]
        self.assertEqual(len(rows), 3, f"Expected 3 replay rows (1 resident + 2 departed), got: {rows}")
        # Sorted by known mhz ascending, then unknown mhz by lowercase BSSID ascending
        self.assertEqual([r["bssidLo"] for r in rows], [
            "aa:bb:cc:dd:ee:02",
            "11:22:33:44:55:aa",
            "11:22:33:44:55:bb",
        ])
        # Resident row inherits ssid/mhz from M.wifi but never leaks live rssi (-42)
        self.assertEqual(rows[0]["ssid"], "CorpWiFi")
        self.assertEqual(rows[0]["mhz"], 2437)
        self.assertIsNone(rows[0]["rssi"])
        self.assertEqual(rows[0]["latestRssi"], -72)
        self.assertEqual(rows[0]["buck"], {"10": -72, "20": -68})

        # Departed emitters have no fabricated ssid/mhz, formatted with ---- and _wfMidMac()
        self.assertEqual(rows[1]["ssid"], "")
        self.assertIsNone(rows[1]["mhz"])
        self.assertEqual(rows[1]["latestRssi"], -80)
        self.assertTrue(rows[1]["label"].startswith("---- 11:22:"))
        self.assertIn("\u2026", rows[1]["label"])
        self.assertEqual(rows[2]["latestRssi"], -60)
        self.assertTrue(rows[2]["label"].startswith("---- 11:22:"))

    def test_uppercase_bssid_matches_lowercase_hists_in_live_mode(self):
        script = _build_replay_prefix() + """
        M.wifi = [
          { bssid: "AA:BB:CC:DD:EE:FF", ssid: "UpperNet", mhz: 5180, rssi: -52, last: NOW_S - 15 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:ff": [
            [NOW_S - 5 * 60 - 5, -62],
            [NOW_S - 30 * 60 - 5, -75],
            [NOW_S - 59 * 60 - 5, -88]
          ]
        };
        drawFx2();
        console.log(JSON.stringify({
          bssidAfter: M.wifi[0].bssid,
          row: _WF_META.rows[0],
          wf: opsByCanvas.wf
        }));
        """
        res = _run_node(script)
        self.assertEqual(res["bssidAfter"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(res["row"]["bssidLo"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(res["row"]["buck"], {"0": -52, "5": -62, "30": -75, "59": -88})

        W = 1660
        step = (W - 192) / 60.0
        bw = max(1, int(-(-step // 1)) - 1)
        bars = _wf_bar_ops(res["wf"])
        bar_xs = sorted({b["x"] for b in bars})
        expected_xs = sorted([round(W - bw - mn * step) for mn in (0, 5, 30, 59)])
        self.assertEqual(bar_xs, expected_xs)

    def test_replay_readout_shows_replay_time_and_never_leaks_live_rssi(self):
        html = _read_index_html()
        ref_time_block = _extract_js_block(html, "function refTimeS(){", "function agoAt(")
        script = _build_replay_prefix() + "\n" + ref_time_block + """
        NOW = Date.UTC(2026, 5, 15, 15, 30, 0);
        var nowS = NOW / 1000;
        var replayT = nowS - 10800; // 12:30 UTC
        M = {
          wifi: [
            { bssid: "AA:BB:CC:DD:EE:01", ssid: "ResidentAP", mhz: 2412, rssi: -42, last: nowS - 5 }
          ]
        };
        var TM_HISTS = {
          "w:aa:bb:cc:dd:ee:01": [[replayT - 600, -78], [nowS - 30, -42]],
          "w:11:22:33:44:55:66": [[replayT - 15, -62]]
        };
        var TM = { on: true, t: replayT };

        _WF_HOVER = { idx: 0, mn: 0 };
        drawFx2();
        var residentMn0 = $("wfReadout").textContent;

        _WF_HOVER = { idx: 0, mn: -1 };
        drawFx2();
        var residentGutter = $("wfReadout").textContent;

        _WF_HOVER = { idx: 1, mn: 0 };
        drawFx2();
        var departedMn0 = $("wfReadout").textContent;

        _WF_HOVER = { idx: 1, mn: -1 };
        drawFx2();
        var departedGutter = $("wfReadout").textContent;

        console.log(JSON.stringify({
          residentMn0: residentMn0,
          residentGutter: residentGutter,
          departedMn0: departedMn0,
          departedGutter: departedGutter
        }));
        """
        res = _run_node(script, env={"TZ": "UTC"})
        self.assertIn("REPLAY 12:30", res["residentMn0"])
        self.assertNotIn("NOW", res["residentMn0"])
        self.assertIn("NO SIGNAL", res["residentMn0"])
        self.assertNotIn("-42 dBm", res["residentMn0"])

        self.assertIn("LATEST", res["residentGutter"])
        self.assertIn("-78 dBm", res["residentGutter"])
        self.assertNotIn("-42 dBm", res["residentGutter"])

        self.assertIn("REPLAY 12:30", res["departedMn0"])
        self.assertNotIn("NOW", res["departedMn0"])
        self.assertIn("-62 dBm", res["departedMn0"])
        self.assertIn("-- MHz", res["departedMn0"])

        self.assertIn("LATEST", res["departedGutter"])
        self.assertIn("-62 dBm", res["departedGutter"])


if __name__ == "__main__":
    unittest.main()
