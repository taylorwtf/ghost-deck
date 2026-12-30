#!/usr/bin/env python3
"""Tests for /api/presence_heat 7-day SQLite aggregation and interactive FX waterfall/heatmap."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _init_collector_db(db_path):
    orig_db = rf_collector.DB
    rf_collector.DB = db_path
    try:
        conn = rf_collector.db_init()
        conn.close()
    finally:
        rf_collector.DB = orig_db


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


def _build_interactive_replay_prefix(wf_dim=(1660, 300), heat_dim=(1660, 160)):
    html = _read_index_html()
    a11y_block = _extract_js_block(html, "var A11Y=(function(){", "function midMac(")
    midmac_line = _extract_js_block(html, "function midMac(", "function fmtDur(")
    fx2_block = _extract_js_block(html, "function drawFx2(){", "var _hudOccSlots=null;")
    return "\n".join([
        "var NOW = 1766000000000;",
        "var NOW_S = NOW / 1000;",
        "var M = { wifi: [] };",
        "var HISTS = {};",
        "var PRES_HEAT = null;",
        "var openedDrawers = [];",
        "function openDrawer(k){ openedDrawers.push(k); }",
        "function sfx(){}",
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
        f"var dims = {{ wf: [{wf_dim[0]}, {wf_dim[1]}], heat: [{heat_dim[0]}, {heat_dim[1]}] }};",
        "var nodes = {};",
        "function $(id) {",
        "  if (!nodes[id]) {",
        "    var d = dims[id] || [0, 0];",
        "    var ops = opsByCanvas[id] || [];",
        "    var ctx = makeCtx(ops);",
        "    var listeners = {};",
        "    nodes[id] = {",
        "      id: id, width: d[0], height: d[1], innerHTML: '', textContent: '',",
        "      style: { cursor: '' },",
        "      getContext: function(){ return ctx; },",
        "      getBoundingClientRect: function(){ return { left: 0, top: 0, width: d[0], height: d[1] }; },",
        "      addEventListener: function(ev, fn){ if (!listeners[ev]) listeners[ev] = []; listeners[ev].push(fn); },",
        "      dispatch: function(ev, payload){ var ls = listeners[ev] || []; for (var i=0;i<ls.length;i++) ls[i](payload || {}); }",
        "    };",
        "  }",
        "  return nodes[id];",
        "}",
        a11y_block,
        midmac_line,
        fx2_block,
    ])


class TestPresenceHeatApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_heat_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_collector_db(self.db_path)

        self.token = "test-presence-heat-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.s2_db = self._orig_s2_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_168_hourly_rows_populate_all_7_local_days_under_2kb_single_indexed_query(self):
        now = time.time()
        now_lt = time.localtime(now)
        y, m, d = now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            expected_total = 0
            # Seed 7 local calendar days x 24 hours (skip future hours on TODAY)
            for dd in range(7):
                for hr in range(24):
                    ts = time.mktime((y, m, d - dd, hr, 15, 0, 0, 0, -1))
                    if ts > now:
                        continue
                    # Varying counts across days/hours; use >60 distinct keys to prove no 60-key cap
                    cnt = 1 + ((dd + hr) % 3)
                    for k in range(cnt):
                        key = f"w:aa:bb:{dd:02x}:{hr:02x}:00:{k:02x}"
                        rows.append((key, ts + k, -65.0))
                        expected_total += 1
            # Add out-of-window rows: 8 days ago and 1 hour in the future
            old_ts = time.mktime((y, m, d - 8, 12, 0, 0, 0, 0, -1))
            rows.append(("w:ff:ff:ff:ff:ff:01", old_ts, -70.0))
            rows.append(("w:ff:ff:ff:ff:ff:02", now + 3600, -50.0))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()

            # Verify EXPLAIN QUERY PLAN uses idx_rssi_hist_ts
            t0 = time.mktime((y, m, d - 6, 0, 0, 0, 0, 0, -1))
            sql, params = deck_server._presence_heat_query_spec(t0, now)
            plan_text = "\n".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))
            self.assertIn("idx_rssi_hist_ts", plan_text)
            self.assertNotIn("SCAN rssi_hist", plan_text)
        finally:
            conn.close()

        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db

        status, raw = self._get("/api/presence_heat")
        self.assertEqual(status, 200)
        self.assertEqual(len(traced), 1, f"Expected strictly 1 SQLite query, got {len(traced)}: {traced}")
        self.assertLess(len(raw), 2048, f"Expected compact payload < 2KB, got {len(raw)} bytes")

        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(data["days"]), 7)
        for dd in range(7):
            self.assertEqual(len(data["days"][dd]), 24)
            self.assertGreater(sum(data["days"][dd]), 0, f"Expected non-zero detections on day -{dd}D")
        self.assertEqual(data["total"], expected_total)
        self.assertEqual(data["peak"], 3)

    def test_empty_db_returns_all_zero_matrix(self):
        status, raw = self._get("/api/presence_heat")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["days"], [[0] * 24 for _ in range(7)])
        self.assertEqual(data["peak"], 0)
        self.assertEqual(data["total"], 0)

    def test_node_id_filtering_and_validation(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            if not deck_server.table_has_column(conn, "rssi_hist", "node_id"):
                conn.execute("ALTER TABLE rssi_hist ADD COLUMN node_id TEXT DEFAULT 'local'")
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)",
                [
                    ("w:11:11:11:11:11:01", now - 60, -60.0, "scout"),
                    ("w:11:11:11:11:11:02", now - 86400 * 3, -62.0, "scout"),
                    ("w:22:22:22:22:22:01", now - 60, -55.0, "alpha"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        st_all, raw_all = self._get("/api/presence_heat")
        self.assertEqual(st_all, 200)
        self.assertEqual(json.loads(raw_all.decode("utf-8"))["total"], 3)

        st_scout, raw_scout = self._get("/api/presence_heat?node_id=scout")
        self.assertEqual(st_scout, 200)
        d_scout = json.loads(raw_scout.decode("utf-8"))
        self.assertEqual(d_scout["total"], 2)
        self.assertGreater(sum(d_scout["days"][3]), 0)

        st_bad, raw_bad = self._get("/api/presence_heat?node_id=../etc")
        self.assertEqual(st_bad, 400)
        self.assertEqual(json.loads(raw_bad.decode("utf-8"))["err"], "invalid_node_id")


class TestFxWaterfallAndHeatUI(unittest.TestCase):
    def test_heat_renders_7d_pres_heat_matrix_across_today_to_minus_6d(self):
        script = _build_interactive_replay_prefix() + """
        HISTS = {};
        var days = [];
        for (var d = 0; d < 7; d++) {
          var row = [];
          for (var h = 0; h < 24; h++) row.push(h === d ? (d + 1) : 0);
          days.push(row);
        }
        PRES_HEAT = { ts: NOW_S, t0: NOW_S - 6 * 86400, days: days, peak: 7, total: 28 };
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res = _run_node(script)
        cell_texts = [
            op for op in res["heat"]
            if op["op"] == "fillText" and op["y"] > 18 and op["textAlign"] == "center"
        ]
        self.assertEqual([t["txt"] for t in cell_texts], ["1", "2", "3", "4", "5", "6", "7"])

    def test_heat_adaptive_header_stride_at_375px_and_medium_width(self):
        # 375px mobile viewport -> canvas logical width ~340px -> labW=44, cw=12.33 (<18) -> stride 3
        script_narrow = _build_interactive_replay_prefix(wf_dim=(340, 220), heat_dim=(340, 160)) + """
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_narrow = _run_node(script_narrow)
        hdrs_narrow = [
            op for op in res_narrow["heat"]
            if op["op"] == "fillText" and abs(op["y"] - 9.0) < 0.01 and op["textAlign"] == "center"
        ]
        self.assertEqual([h["txt"] for h in hdrs_narrow], ["00", "03", "06", "09", "12", "15", "18", "21"])
        # Verify adjacent label separation >= 6px (2 digits at 9px monospace ~= 11px wide)
        for i in range(1, len(hdrs_narrow)):
            gap = (hdrs_narrow[i]["x"] - hdrs_narrow[i - 1]["x"]) - 11.0
            self.assertGreaterEqual(gap, 6.0, f"Narrow header gap too small: {gap:.2f}px")

        # Medium width -> W2=560 -> labW=58, cw=20.92 (18 <= cw < 26) -> stride 2
        script_med = _build_interactive_replay_prefix(wf_dim=(560, 240), heat_dim=(560, 160)) + """
        drawFx2();
        console.log(JSON.stringify({ heat: opsByCanvas.heat }));
        """
        res_med = _run_node(script_med)
        hdrs_med = [
            op for op in res_med["heat"]
            if op["op"] == "fillText" and abs(op["y"] - 9.0) < 0.01 and op["textAlign"] == "center"
        ]
        self.assertEqual([h["txt"] for h in hdrs_med], [f"{h:02d}" for h in range(0, 24, 2)])

    def test_wf_labels_standby_hover_readout_and_click_open_drawer(self):
        # Empty state -> STANDBY below 18px header
        script_empty = _build_interactive_replay_prefix() + """
        M.wifi = [];
        drawFx2();
        console.log(JSON.stringify({ wf: opsByCanvas.wf, readout: $("wfReadout").textContent }));
        """
        res_empty = _run_node(script_empty)
        standby = [
            op for op in res_empty["wf"]
            if op["op"] == "fillText" and op["y"] > 18 and "STANDBY" in op["txt"]
        ]
        self.assertEqual(len(standby), 1, f"Expected STANDBY message in empty #wf, got: {res_empty['wf']}")
        self.assertIn("STANDBY", res_empty["readout"])

        # Populated with 6 APs -> left labels + hover readout + click -> openDrawer("w:<bssid>")
        script_pop = _build_interactive_replay_prefix() + """
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "", mhz: 2437, rssi: -62, last: NOW_S - 120 },
          { bssid: "aa:bb:cc:dd:ee:03", ssid: "GuestNet", mhz: 2462, rssi: -75, last: NOW_S - 300 },
          { bssid: "aa:bb:cc:dd:ee:04", ssid: "Lab5G", mhz: 5180, rssi: -52, last: NOW_S - 60 },
          { bssid: "aa:bb:cc:dd:ee:05", ssid: "VeryLongEnterpriseAccessPointName", mhz: 5240, rssi: -68, last: NOW_S - 600 },
          { bssid: "aa:bb:cc:dd:ee:06", ssid: "", mhz: 5745, rssi: -88, last: NOW_S - 900 }
        ];
        drawFx2();
        var initialOps = opsByCanvas.wf.slice();
        var wf = $("wf");
        // Hover row 0 (2412 CorpWiFi) at right edge (NOW, mn=0)
        wf.dispatch("mousemove", { clientX: 1650, clientY: 18 + 9 });
        var hoverReadout = $("wfReadout").textContent;
        // Click row 3 (5180 Lab5G -> aa:bb:cc:dd:ee:04)
        wf.dispatch("click", { clientX: 300, clientY: 18 + 3 * 18 + 9 });
        // Leave canvas
        wf.dispatch("mouseleave", {});
        var leaveReadout = $("wfReadout").textContent;
        console.log(JSON.stringify({
          initialOps: initialOps,
          hoverReadout: hoverReadout,
          leaveReadout: leaveReadout,
          openedDrawers: openedDrawers
        }));
        """
        res_pop = _run_node(script_pop)
        gutter_labels = [
            op["txt"] for op in res_pop["initialOps"]
            if op["op"] == "fillText" and op["y"] > 18 and op["x"] < 192
        ]
        self.assertEqual(len(gutter_labels), 6)
        self.assertTrue(gutter_labels[0].startswith("2412 CorpWiFi"))
        self.assertIn("2437 aa:bb:", gutter_labels[1])
        self.assertIn("\u2026", gutter_labels[1])  # middle-ellipsized BSSID
        self.assertTrue(gutter_labels[3].startswith("5180 Lab5G"))
        self.assertTrue(gutter_labels[4].endswith("\u2026"))  # truncated long SSID

        self.assertIn("2412 MHz", res_pop["hoverReadout"])
        self.assertIn("CorpWiFi", res_pop["hoverReadout"])
        self.assertIn("-48 dBm", res_pop["hoverReadout"])
        self.assertIn("NOW", res_pop["hoverReadout"])
        self.assertEqual(res_pop["openedDrawers"], ["w:aa:bb:cc:dd:ee:04"])
        self.assertIn("HOVER ROW", res_pop["leaveReadout"])
        self.assertIn("TAP", res_pop["leaveReadout"])
        self.assertIn("ARROWS", res_pop["leaveReadout"])

    def test_wf_readout_wrapping_and_canvas_aria_focus_markup(self):
        html = _read_index_html()
        readout_m = re.search(r'<div\b[^>]*\bid="wfReadout"[^>]*>', html)
        self.assertIsNotNone(readout_m, "#wfReadout element not found")
        readout_tag = readout_m.group(0)
        self.assertIn("white-space:normal", readout_tag)
        self.assertIn("word-wrap:break-word", readout_tag)
        self.assertIn("overflow-wrap:break-word", readout_tag)
        self.assertIn("line-height:1.35", readout_tag)
        self.assertNotIn("white-space:nowrap", readout_tag)
        self.assertNotIn("overflow:hidden", readout_tag)
        self.assertNotIn("text-overflow:ellipsis", readout_tag)

        wf_m = re.search(r'<canvas\b[^>]*\bid="wf"[^>]*>', html)
        self.assertIsNotNone(wf_m, "#wf canvas element not found")
        wf_tag = wf_m.group(0)
        self.assertIn('tabindex="0"', wf_tag)
        self.assertIn('role="application"', wf_tag)
        aria_m = re.search(r'aria-label="([^"]+)"', wf_tag)
        self.assertIsNotNone(aria_m, "#wf missing aria-label")
        aria_label = aria_m.group(1).lower()
        self.assertIn("arrow", aria_label)
        self.assertIn("enter", aria_label)
        self.assertIn("escape", aria_label)

        # Verify #wf:focus is present in both WCAG 2.2 G195 focus rules (2px outline + inset -2px)
        self.assertRegex(
            html,
            r"#hudScopeC:focus,#wf:focus\{outline:2px solid var\(--ui-border-active\)",
        )
        self.assertRegex(
            html,
            r"#hudScopeC:focus,#wf:focus\{outline-offset:-2px\}",
        )

    def test_wf_keyboard_navigation_and_guards(self):
        script = _build_interactive_replay_prefix() + """
        var sfxCalls = [];
        sfx = function(kind){ sfxCalls.push(kind); };
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "GuestNet", mhz: 2462, rssi: -72, last: NOW_S - 15 },
          { bssid: "aa:bb:cc:dd:ee:03", ssid: "Lab5G", mhz: 5180, rssi: -55, last: NOW_S - 20 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:02": [
            [NOW_S - 10, -72],
            [NOW_S - 125, -61]
          ]
        };
        drawFx2();
        var wf = $("wf");
        function fireKey(key, extra) {
          var prevented = false, stopped = false;
          var ev = {
            key: key,
            keyCode: 0,
            altKey: false,
            ctrlKey: false,
            metaKey: false,
            preventDefault: function(){ prevented = true; },
            stopPropagation: function(){ stopped = true; }
          };
          if (extra) {
            for (var p in extra) {
              if (Object.prototype.hasOwnProperty.call(extra, p)) ev[p] = extra[p];
            }
          }
          wf.dispatch("keydown", ev);
          return {
            prevented: prevented,
            stopped: stopped,
            hover: _WF_HOVER ? { idx: _WF_HOVER.idx, mn: _WF_HOVER.mn } : null,
            readout: $("wfReadout").textContent
          };
        }

        // ArrowDown selects row 0 at NOW (mn=0), then row 1
        var d0 = fireKey("ArrowDown");
        var d1 = fireKey("ArrowDown");
        // ArrowLeft steps mn toward -60m (0 -> 1 -> 2), matching -2m history bucket (-61 dBm)
        var l1 = fireKey("ArrowLeft");
        var l2 = fireKey("ArrowLeft");
        // ArrowRight steps back toward NOW (2 -> 1 -> 0) and clamps at 0
        var r1 = fireKey("ArrowRight");
        var r0 = fireKey("ArrowRight");
        var rClamp = fireKey("ArrowRight");
        // Modifier keys must be ignored
        var modIgnored = fireKey("ArrowDown", { ctrlKey: true });
        var altIgnored = fireKey("Enter", { altKey: true });
        // Enter opens drawer for selected row 1
        var enterRes = fireKey("Enter");
        // ArrowUp moves back to row 0, then Space opens drawer for row 0
        var u0 = fireKey("ArrowUp");
        var spaceRes = fireKey(" ");
        // ArrowUp from row 0 wraps to last row (2)
        var uWrap = fireKey("ArrowUp");
        // Escape clears selection and stops propagation
        var escRes = fireKey("Escape");
        // Select again and blur -> clears selection
        var dAgain = fireKey("ArrowDown");
        wf.dispatch("blur", {});
        var blurHover = _WF_HOVER;
        var blurReadout = $("wfReadout").textContent;
        // Out-of-range _WF_HOVER.idx when live rows shrink between draws
        _WF_HOVER = { idx: 99, mn: 0 };
        var staleEnter = fireKey("Enter");
        // Empty standby state guard
        M.wifi = [];
        drawFx2();
        var emptyDown = fireKey("ArrowDown");
        var emptyLeft = fireKey("ArrowLeft");
        var emptyEnter = fireKey("Enter");

        console.log(JSON.stringify({
          d0: d0, d1: d1, l1: l1, l2: l2, r1: r1, r0: r0, rClamp: rClamp,
          modIgnored: modIgnored, altIgnored: altIgnored,
          enterRes: enterRes, u0: u0, spaceRes: spaceRes, uWrap: uWrap,
          escRes: escRes, dAgain: dAgain,
          blurHover: blurHover, blurReadout: blurReadout,
          staleEnter: staleEnter,
          emptyDown: emptyDown, emptyLeft: emptyLeft, emptyEnter: emptyEnter,
          openedDrawers: openedDrawers, sfxCalls: sfxCalls
        }));
        """
        res = _run_node(script)
        self.assertEqual(res["d0"]["hover"], {"idx": 0, "mn": 0})
        self.assertTrue(res["d0"]["prevented"])
        self.assertIn("2412 MHz", res["d0"]["readout"])
        self.assertIn("CorpWiFi", res["d0"]["readout"])
        self.assertIn("NOW", res["d0"]["readout"])

        self.assertEqual(res["d1"]["hover"], {"idx": 1, "mn": 0})
        self.assertEqual(res["l1"]["hover"], {"idx": 1, "mn": 1})
        self.assertEqual(res["l2"]["hover"], {"idx": 1, "mn": 2})
        self.assertIn("-2m", res["l2"]["readout"])
        self.assertIn("-61 dBm", res["l2"]["readout"])

        self.assertEqual(res["r1"]["hover"], {"idx": 1, "mn": 1})
        self.assertEqual(res["r0"]["hover"], {"idx": 1, "mn": 0})
        self.assertEqual(res["rClamp"]["hover"], {"idx": 1, "mn": 0})

        self.assertFalse(res["modIgnored"]["prevented"])
        self.assertEqual(res["modIgnored"]["hover"], {"idx": 1, "mn": 0})
        self.assertFalse(res["altIgnored"]["prevented"])

        self.assertTrue(res["enterRes"]["prevented"])
        self.assertEqual(res["u0"]["hover"], {"idx": 0, "mn": 0})
        self.assertTrue(res["spaceRes"]["prevented"])
        self.assertEqual(res["uWrap"]["hover"], {"idx": 2, "mn": 0})

        self.assertTrue(res["escRes"]["prevented"])
        self.assertTrue(res["escRes"]["stopped"])
        self.assertIsNone(res["escRes"]["hover"])
        self.assertIn("HOVER ROW", res["escRes"]["readout"])

        self.assertEqual(res["dAgain"]["hover"], {"idx": 0, "mn": 0})
        self.assertIsNone(res["blurHover"])
        self.assertIn("HOVER ROW", res["blurReadout"])

        self.assertIsNone(res["staleEnter"]["hover"])
        self.assertIsNone(res["emptyDown"]["hover"])
        self.assertIsNone(res["emptyLeft"]["hover"])
        self.assertIsNone(res["emptyEnter"]["hover"])
        self.assertEqual(res["openedDrawers"], ["w:aa:bb:cc:dd:ee:02", "w:aa:bb:cc:dd:ee:01"])
        self.assertEqual(res["sfxCalls"], ["detent", "detent"])

    def test_wf_touch_first_tap_inspects_second_tap_opens_and_drag_ignored(self):
        script = _build_interactive_replay_prefix() + """
        var sfxCalls = [];
        sfx = function(kind){ sfxCalls.push(kind); };
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "GuestNet", mhz: 2462, rssi: -75, last: NOW_S - 15 }
        ];
        drawFx2();
        var wf = $("wf");

        function tap(x0, y0, x1, y1) {
          var startPrevented = false;
          wf.dispatch("touchstart", {
            touches: [{ clientX: x0, clientY: y0 }],
            preventDefault: function(){ startPrevented = true; }
          });
          wf.dispatch("touchend", {
            changedTouches: [{ clientX: x1, clientY: y1 }]
          });
          return {
            startPrevented: startPrevented,
            hover: _WF_HOVER ? { idx: _WF_HOVER.idx, mn: _WF_HOVER.mn } : null,
            readout: $("wfReadout").textContent,
            drawers: openedDrawers.slice()
          };
        }

        // First tap on row 0 at right edge (NOW, mn=0) -> inspects without opening drawer
        var firstTap = tap(1650, 18 + 9, 1652, 18 + 11);
        // Trailing synthetic mousemove (e.g. landing in header after readout wraps), mouseleave, and click within 500ms must be suppressed
        wf.dispatch("mousemove", { clientX: 1652, clientY: 5 });
        wf.dispatch("mouseleave", {});
        var hoverAfterSyntheticMove = _WF_HOVER ? { idx: _WF_HOVER.idx, mn: _WF_HOVER.mn } : null;
        wf.dispatch("click", { clientX: 1652, clientY: 18 + 11 });
        var drawersAfterSyntheticClick = openedDrawers.slice();

        // Drag >= 10px (vertical scroll) must be ignored
        var dragRes = tap(1650, 18 + 18 + 9, 1650, 18 + 18 + 21);

        // Tap on row 1 (different row) -> switches inspection without opening drawer
        var switchRowTap = tap(1650, 18 + 18 + 9, 1650, 18 + 18 + 9);

        // Second tap on same selected row 1 -> opens drawer once; trailing click suppressed
        var secondTap = tap(1640, 18 + 18 + 9, 1640, 18 + 18 + 9);
        wf.dispatch("click", { clientX: 1640, clientY: 18 + 18 + 9 });
        var drawersAfterSecondClick = openedDrawers.slice();

        console.log(JSON.stringify({
          firstTap: firstTap,
          hoverAfterSyntheticMove: hoverAfterSyntheticMove,
          drawersAfterSyntheticClick: drawersAfterSyntheticClick,
          dragRes: dragRes,
          switchRowTap: switchRowTap,
          secondTap: secondTap,
          drawersAfterSecondClick: drawersAfterSecondClick,
          sfxCalls: sfxCalls
        }));
        """
        res = _run_node(script)
        self.assertFalse(res["firstTap"]["startPrevented"])
        self.assertEqual(res["firstTap"]["hover"], {"idx": 0, "mn": 0})
        self.assertEqual(res["hoverAfterSyntheticMove"], {"idx": 0, "mn": 0})
        self.assertIn("2412 MHz", res["firstTap"]["readout"])
        self.assertIn("CorpWiFi", res["firstTap"]["readout"])
        self.assertIn("-48 dBm", res["firstTap"]["readout"])
        self.assertEqual(res["firstTap"]["drawers"], [])
        self.assertEqual(res["drawersAfterSyntheticClick"], [])

        # Vertical drag >= 10px preserved previous hover and did not open drawer
        self.assertEqual(res["dragRes"]["hover"], {"idx": 0, "mn": 0})
        self.assertEqual(res["dragRes"]["drawers"], [])

        # Tapping row 1 switched selection without opening drawer
        self.assertEqual(res["switchRowTap"]["hover"], {"idx": 1, "mn": 0})
        self.assertIn("GuestNet", res["switchRowTap"]["readout"])
        self.assertEqual(res["switchRowTap"]["drawers"], [])

        # Second tap on row 1 opened drawer once and suppressed trailing synthetic click
        self.assertEqual(res["secondTap"]["drawers"], ["w:aa:bb:cc:dd:ee:02"])
        self.assertEqual(res["drawersAfterSecondClick"], ["w:aa:bb:cc:dd:ee:02"])
        self.assertEqual(res["sfxCalls"], ["detent"])

    def test_wf_hover_sweep_isolates_heat_sync_and_legends_with_offscreen_cache(self):
        script = _build_interactive_replay_prefix() + """
        // Enable drawImage on #wf canvas context and track base-canvas renders + drawHeat/syncCanvasSize/legend writes
        var drawImageCalls = 0;
        var baseCanvasOps = [];
        var origCreateEl = document.createElement;
        document.createElement = function(tag) {
          var ops = [];
          baseCanvasOps.push(ops);
          return { width: 8, height: 8, getContext: function(){ return makeCtx(ops); } };
        };
        var wfNode = $("wf");
        var wfCtx = wfNode.getContext("2d");
        wfCtx.drawImage = function(img, x, y) {
          drawImageCalls++;
          opsByCanvas.wf.push({ op: "drawImage", hasImg: !!img, x: x, y: y });
        };

        var syncCalls = 0;
        function syncCanvasSize(cv) { syncCalls++; }
        var heatCalls = 0;
        var origDrawFxHeat = drawFxHeat;
        drawFxHeat = function() { heatCalls++; return origDrawFxHeat.apply(this, arguments); };

        var legendWrites = { wfLegend: 0, heatLegend: 0 };
        ["wfLegend", "heatLegend"].forEach(function(id) {
          var node = $(id);
          var val = node.innerHTML || "";
          Object.defineProperty(node, "innerHTML", {
            get: function() { return val; },
            set: function(v) { legendWrites[id]++; val = v; }
          });
        });

        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "Lab5G", mhz: 5180, rssi: -55, last: NOW_S - 60 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [[NOW_S - 60, -50], [NOW_S - 300, -62]],
          "w:aa:bb:cc:dd:ee:02": [[NOW_S - 120, -58], [NOW_S - 600, -70]]
        };

        drawFx2();
        var afterInit = {
          heatCalls: heatCalls,
          syncCalls: syncCalls,
          wfLegendWrites: legendWrites.wfLegend,
          heatLegendWrites: legendWrites.heatLegend,
          drawImageCalls: drawImageCalls,
          heatOpsLen: opsByCanvas.heat.length,
          baseOpsLen: baseCanvasOps.length ? baseCanvasOps[baseCanvasOps.length - 1].length : 0
        };

        // Sweep all 60 minute bins across row 0, then leave
        var plotX = _WF_META.plotX, plotW = _WF_META.plotW;
        for (var b = 0; b < 60; b++) {
          var cx = plotX + Math.round((b + 0.5) * (plotW / 60));
          wfNode.dispatch("mousemove", { clientX: cx, clientY: 18 + 9 });
        }
        wfNode.dispatch("mouseleave", {});

        var afterSweep = {
          heatCalls: heatCalls - afterInit.heatCalls,
          syncCalls: syncCalls - afterInit.syncCalls,
          wfLegendWrites: legendWrites.wfLegend - afterInit.wfLegendWrites,
          heatLegendWrites: legendWrites.heatLegend - afterInit.heatLegendWrites,
          drawImageCalls: drawImageCalls - afterInit.drawImageCalls,
          heatOpsDelta: opsByCanvas.heat.length - afterInit.heatOpsLen,
          baseOpsDelta: (baseCanvasOps.length ? baseCanvasOps[baseCanvasOps.length - 1].length : 0) - afterInit.baseOpsLen,
          leaveReadout: $("wfReadout").textContent
        };

        // Second drawFx2 with identical legend keys should still skip innerHTML rewrites
        drawFx2();
        var afterSecondDraw = {
          wfLegendWrites: legendWrites.wfLegend - afterInit.wfLegendWrites,
          heatLegendWrites: legendWrites.heatLegend - afterInit.heatLegendWrites
        };

        console.log(JSON.stringify({
          afterInit: afterInit,
          afterSweep: afterSweep,
          afterSecondDraw: afterSecondDraw
        }));
        """
        res = _run_node(script)
        self.assertEqual(res["afterInit"]["heatCalls"], 1)
        self.assertEqual(res["afterInit"]["wfLegendWrites"], 1)
        self.assertEqual(res["afterInit"]["heatLegendWrites"], 1)
        self.assertGreater(res["afterInit"]["baseOpsLen"], 0)
        self.assertEqual(res["afterInit"]["drawImageCalls"], 1)

        # 60-bin hover sweep + mouseleave: 0 heat calls, 0 syncCanvasSize, 0 legend rewrites, 0 base rebuilds
        self.assertEqual(res["afterSweep"]["heatCalls"], 0)
        self.assertEqual(res["afterSweep"]["syncCalls"], 0)
        self.assertEqual(res["afterSweep"]["wfLegendWrites"], 0)
        self.assertEqual(res["afterSweep"]["heatLegendWrites"], 0)
        self.assertEqual(res["afterSweep"]["heatOpsDelta"], 0)
        self.assertEqual(res["afterSweep"]["baseOpsDelta"], 0)
        self.assertEqual(res["afterSweep"]["drawImageCalls"], 61)
        self.assertIn("HOVER ROW", res["afterSweep"]["leaveReadout"])

        # Re-calling drawFx2 with same legend key does not rewrite legend innerHTML
        self.assertEqual(res["afterSecondDraw"]["wfLegendWrites"], 0)
        self.assertEqual(res["afterSecondDraw"]["heatLegendWrites"], 0)

    def test_wf_touch_swipe_exclusion_scrub_and_tap(self):
        html = _read_index_html()
        swipe_helper_block = _extract_js_block(html, "function isEditableTarget(el){", "function loadKeysEnabled(){")
        doc_swipe_block = _extract_js_block(html, "var swX=null,swY=null;", "// ===== Stage3 pro layer =====")
        script = _build_interactive_replay_prefix() + "\n" + swipe_helper_block + """
        var docListeners = {};
        document.addEventListener = function(ev, fn) {
          if (!docListeners[ev]) docListeners[ev] = [];
          docListeners[ev].push(fn);
        };
        function dispatchDoc(ev, payload) {
          var ls = docListeners[ev] || [];
          for (var i = 0; i < ls.length; i++) ls[i](payload || {});
        }
        var VIEW = "fx";
        function getViewOrder() { return ["hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act"]; }
        function setView(v) { VIEW = v; }
        """ + doc_swipe_block + """
        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:04", ssid: "Lab5G", mhz: 5180, rssi: -52, last: NOW_S - 60 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [[NOW_S - 15 * 60, -61], [NOW_S - 5 * 60, -50]],
          "w:aa:bb:cc:dd:ee:04": [[NOW_S - 12 * 60, -52]]
        };
        drawFx2();
        var wf = $("wf");
        wf.nodeType = 1;
        wf.tagName = "CANVAS";
        var excluded = isSwipeExcludedTarget(wf);

        // 140px horizontal touch drag on #wf: scrubs readout, keeps VIEW === "fx", does not open drawer
        var prevented = 0;
        var startX = 1400, y0 = 18 + 9;
        var tsEv = { target: wf, touches: [{ clientX: startX, clientY: y0 }] };
        wf.dispatch("touchstart", tsEv);
        dispatchDoc("touchstart", tsEv);
        var tmEv = {
          target: wf,
          touches: [{ clientX: startX - 140, clientY: y0 }],
          preventDefault: function(){ prevented++; }
        };
        wf.dispatch("touchmove", tmEv);
        var dragReadout = $("wfReadout").textContent;
        var teEv = {
          target: wf,
          changedTouches: [{ clientX: startX - 140, clientY: y0 }],
          preventDefault: function(){ prevented++; }
        };
        wf.dispatch("touchend", teEv);
        dispatchDoc("touchend", teEv);
        var viewAfterDrag = VIEW;
        var drawersAfterDrag = openedDrawers.slice();

        // First tap on row 1 (5180 Lab5G) -> inspects row 1 without opening drawer
        var tapY = 18 + 18 + 9;
        var tapStart = { target: wf, touches: [{ clientX: 500, clientY: tapY }] };
        wf.dispatch("touchstart", tapStart);
        dispatchDoc("touchstart", tapStart);
        var tapEnd = {
          target: wf,
          changedTouches: [{ clientX: 502, clientY: tapY + 1 }],
          preventDefault: function(){ prevented++; }
        };
        wf.dispatch("touchend", tapEnd);
        dispatchDoc("touchend", tapEnd);
        wf.dispatch("click", { clientX: 502, clientY: tapY + 1 });
        var drawersAfterFirstTap = openedDrawers.slice();
        var readoutAfterFirstTap = $("wfReadout").textContent;

        // Second tap on same selected row 1 -> opens drawer once (even with trailing synthetic click)
        wf.dispatch("touchstart", tapStart);
        dispatchDoc("touchstart", tapStart);
        wf.dispatch("touchend", tapEnd);
        dispatchDoc("touchend", tapEnd);
        wf.dispatch("click", { clientX: 502, clientY: tapY + 1 });
        var drawersAfterTap = openedDrawers.slice();
        var viewAfterTap = VIEW;

        // touchcancel clears active cursor
        wf.dispatch("touchcancel", {});
        var readoutAfterCancel = $("wfReadout").textContent;

        console.log(JSON.stringify({
          excluded: excluded,
          prevented: prevented,
          dragReadout: dragReadout,
          viewAfterDrag: viewAfterDrag,
          drawersAfterDrag: drawersAfterDrag,
          drawersAfterFirstTap: drawersAfterFirstTap,
          readoutAfterFirstTap: readoutAfterFirstTap,
          drawersAfterTap: drawersAfterTap,
          viewAfterTap: viewAfterTap,
          readoutAfterCancel: readoutAfterCancel
        }));
        """
        res = _run_node(script)
        self.assertTrue(res["excluded"])
        self.assertGreater(res["prevented"], 0)
        self.assertIn("2412 MHz", res["dragReadout"])
        self.assertIn("CorpWiFi", res["dragReadout"])
        self.assertEqual(res["viewAfterDrag"], "fx")
        self.assertEqual(res["drawersAfterDrag"], [])
        self.assertEqual(res["drawersAfterFirstTap"], [])
        self.assertIn("Lab5G", res["readoutAfterFirstTap"])
        self.assertEqual(res["drawersAfterTap"], ["w:aa:bb:cc:dd:ee:04"])
        self.assertEqual(res["viewAfterTap"], "fx")
        self.assertIn("HOVER ROW", res["readoutAfterCancel"])

    def test_wf_keyboard_navigation_and_aria_attributes(self):
        html = _read_index_html()
        m = re.search(r'<canvas\s+id="wf"[^>]*>', html)
        self.assertIsNotNone(m, "Missing <canvas id=\"wf\"> tag")
        tag = m.group(0)
        self.assertIn('tabindex="0"', tag)
        self.assertIn('role="application"', tag)
        self.assertIn('aria-label="', tag)

        script = _build_interactive_replay_prefix() + """
        var heatCalls = 0;
        var origDrawFxHeat = drawFxHeat;
        drawFxHeat = function() { heatCalls++; return origDrawFxHeat.apply(this, arguments); };

        M.wifi = [
          { bssid: "aa:bb:cc:dd:ee:01", ssid: "CorpWiFi", mhz: 2412, rssi: -48, last: NOW_S - 10 },
          { bssid: "aa:bb:cc:dd:ee:02", ssid: "Lab5G", mhz: 5180, rssi: -52, last: NOW_S - 60 }
        ];
        HISTS = {
          "w:aa:bb:cc:dd:ee:01": [[NOW_S - 10, -48], [NOW_S - 65, -55]],
          "w:aa:bb:cc:dd:ee:02": [[NOW_S - 10, -52], [NOW_S - 65, -60]]
        };
        drawFx2();
        var initHeat = heatCalls;
        var wf = $("wf");
        function sendKey(k) {
          var p = false, s = false;
          wf.dispatch("keydown", {
            key: k,
            preventDefault: function(){ p = true; },
            stopPropagation: function(){ s = true; }
          });
          return { p: p, s: s, readout: $("wfReadout").textContent, hover: _WF_HOVER };
        }
        var kDown1 = sendKey("ArrowDown");
        var kDown2 = sendKey("ArrowDown");
        var kLeft = sendKey("ArrowLeft");
        var kRight = sendKey("ArrowRight");
        var kUp = sendKey("ArrowUp");
        var kEnter = sendKey("Enter");
        var kDown3 = sendKey("ArrowDown");
        var kSpace = sendKey(" ");
        var kEsc = sendKey("Escape");

        console.log(JSON.stringify({
          heatDelta: heatCalls - initHeat,
          kDown1: kDown1,
          kDown2: kDown2,
          kLeft: kLeft,
          kRight: kRight,
          kUp: kUp,
          kEnter: kEnter,
          kSpace: kSpace,
          kEsc: kEsc,
          openedDrawers: openedDrawers
        }));
        """
        res = _run_node(script)
        self.assertEqual(res["heatDelta"], 0)
        self.assertEqual(res["kDown1"]["hover"], {"idx": 0, "mn": 0})
        self.assertIn("CorpWiFi", res["kDown1"]["readout"])
        self.assertEqual(res["kDown2"]["hover"], {"idx": 1, "mn": 0})
        self.assertIn("Lab5G", res["kDown2"]["readout"])
        self.assertEqual(res["kLeft"]["hover"], {"idx": 1, "mn": 1})
        self.assertIn("-1m", res["kLeft"]["readout"])
        self.assertEqual(res["kRight"]["hover"], {"idx": 1, "mn": 0})
        self.assertIn("NOW", res["kRight"]["readout"])
        self.assertEqual(res["kUp"]["hover"], {"idx": 0, "mn": 0})
        self.assertEqual(res["openedDrawers"], ["w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:02"])
        self.assertIsNone(res["kEsc"]["hover"])
        self.assertIn("HOVER ROW", res["kEsc"]["readout"])

    def test_wf_time_machine_filters_live_only_emitters(self):
        html = _read_index_html()
        ref_time_block = _extract_js_block(html, "function refTimeS(){", "function agoAt(")
        script = _build_interactive_replay_prefix() + "\n" + ref_time_block + """
        NOW = Date.UTC(2026, 5, 15, 15, 30, 0);
        var nowS = NOW / 1000;
        var replayT = nowS - 7200; // 2 hours earlier
        var TM = { on: true, t: replayT };
        var TM_HISTS = {};
        M.wifi = [];
        // 45 live-only emitters (only seen near nowS, outside replay window)
        for (var i = 0; i < 45; i++) {
          var b = "aa:00:00:00:00:" + (i < 16 ? "0" : "") + i.toString(16);
          M.wifi.push({ bssid: b, ssid: "LiveAP_" + i, mhz: 2412 + (i % 11) * 5, rssi: -60, last: nowS - 15 });
          HISTS["w:" + b] = [[nowS - 60, -60]];
        }
        // 5 historical emitters active inside [replayT - 3600, replayT]
        for (var j = 0; j < 5; j++) {
          var hb = "bb:00:00:00:00:0" + j;
          M.wifi.push({ bssid: hb, ssid: "ReplayAP_" + j, mhz: 5180 + j * 20, rssi: -55, last: nowS - 10 });
          TM_HISTS["w:" + hb] = [[replayT - (j + 1) * 120, -55 - j * 3]];
        }
        drawFx2();
        console.log(JSON.stringify({
          rowCount: _WF_META.rows.length,
          totalRows: _WF_META.totalRows,
          hiddenRows: _WF_META.hiddenRows,
          rh: _WF_META.rh,
          wf: opsByCanvas.wf
        }));
        """
        res = _run_node(script, env={"TZ": "UTC"})
        self.assertEqual(res["rowCount"], 5)
        self.assertEqual(res["totalRows"], 5)
        self.assertEqual(res["hiddenRows"], 0)
        self.assertGreaterEqual(res["rh"], 10)
        gutter_labels = [
            op["txt"] for op in res["wf"]
            if op["op"] == "fillText" and op["y"] > 18 and op["x"] < 192
        ]
        self.assertEqual(len(gutter_labels), 5)
        for j in range(5):
            self.assertIn(f"ReplayAP_{j}", gutter_labels[j])
        self.assertFalse(any("LiveAP_" in lbl for lbl in gutter_labels))

    def test_wf_dense_80_emitters_preserves_labels_and_overflow_across_viewports(self):
        cases = [
            ("desktop", (1660, 300), 10, 192, "MORE EMITTERS (5 GHZ)"),
            ("tablet", (1200, 217), 10, 192, "+62 MORE EMITTERS (5 GHZ)"),
            ("mobile", (360, 180), 9, 116, "MORE (2.4/5 GHZ)"),
        ]
        for name, dim, min_rh, lab_w, expected_notice in cases:
            with self.subTest(viewport=name, dim=dim):
                script = _build_interactive_replay_prefix(wf_dim=dim, heat_dim=(dim[0], 160)) + """
                M.wifi = [];
                for (var i = 0; i < 80; i++) {
                  var is5 = (i >= 18);
                  var mhz = is5 ? (5180 + (i - 18) * 5) : (2412 + (i % 11) * 5);
                  var hex = (i < 16 ? "0" : "") + i.toString(16);
                  M.wifi.push({
                    bssid: "cc:dd:ee:ff:00:" + hex,
                    ssid: (is5 ? "AP5G_" : "AP24_") + i,
                    mhz: mhz,
                    rssi: -50 - (i % 35),
                    last: NOW_S - 30
                  });
                }
                drawFx2();
                console.log(JSON.stringify({
                  rh: _WF_META.rh,
                  visCount: _WF_META.rows.length,
                  totalRows: _WF_META.totalRows,
                  hiddenRows: _WF_META.hiddenRows,
                  plotBottom: _WF_META.plotBottom,
                  footerH: _WF_META.footerH,
                  overflowText: _WF_META.overflowText,
                  readout: $("wfReadout").textContent,
                  wf: opsByCanvas.wf
                }));
                """
                res = _run_node(script)
                self.assertEqual(res["totalRows"], 80)
                self.assertGreaterEqual(res["rh"], min_rh)
                self.assertGreater(res["hiddenRows"], 0)
                self.assertEqual(res["visCount"] + res["hiddenRows"], 80)
                self.assertGreater(res["footerH"], 0)

                # Every visible row renders a gutter label inside [topPad, plotBottom)
                gutter_labels = [
                    op["txt"] for op in res["wf"]
                    if op["op"] == "fillText"
                    and op["y"] > 18
                    and op["y"] < res["plotBottom"]
                    and op["x"] < lab_w
                ]
                self.assertEqual(len(gutter_labels), res["visCount"])

                # Overflow footer text rendered in canvas footer band and count reflected in #wfReadout
                footer_texts = [
                    op["txt"] for op in res["wf"]
                    if op["op"] == "fillText" and op["y"] >= res["plotBottom"]
                ]
                self.assertEqual(len(footer_texts), 1)
                self.assertIn(f"+{res['hiddenRows']} ", footer_texts[0])
                self.assertIn(expected_notice, footer_texts[0])
                self.assertIn(f"+{res['hiddenRows']} MORE", res["readout"])
                if name == "tablet":
                    self.assertEqual(res["visCount"], 18)
                    self.assertEqual(res["hiddenRows"], 62)
                    self.assertIn("SHOWING 18 OF 80", footer_texts[0])

    def test_index_html_passes_strict_es5_acorn(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn not installed")
        html = _read_index_html()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)
        for idx, body in enumerate(scripts):
            if not body.strip():
                continue
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=body,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"Inline script #{idx} failed acorn --ecma5:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
