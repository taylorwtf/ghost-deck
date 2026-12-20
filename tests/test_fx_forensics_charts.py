#!/usr/bin/env python3
"""Backend and frontend unit tests for FX 7-day heatmap, 60-minute fetch, and calendar-day bucketing."""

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


def _create_rssi_hist_db(db_path, rows=()):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts)")
    conn.execute("CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts)")
    if rows:
        conn.executemany("INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found in deck/index.html: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found in deck/index.html: {end_marker!r}")
    return html[start:end]


def _run_node(script_body, env_extra=None):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [node, "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestFxHeatBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_fx_heat_")
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self.token = "test-fx-heat-token-0123456789abcdef"

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_fx_heat_bundle_7day_grouping_and_index_plan(self):
        now = time.time()
        base_hour = int(now // 3600) * 3600
        rows = []
        expected = {}
        # Populate 7 days of hourly data with multiple keys and samples per hour
        for day_ago in range(7):
            h_ts = base_hour - day_ago * 86400
            count = day_ago + 2
            for j in range(count):
                rows.append((f"w:aa:bb:cc:dd:0{j % 3}:0{day_ago}", h_ts + j * 120.5, -60 - j))
            expected[h_ts] = count

        db_path = os.path.join(self.tmpdir, "rf_7d.db")
        _create_rssi_hist_db(db_path, rows)
        deck_server.RFDB = db_path

        out = deck_server.fx_heat_bundle()
        self.assertIn("ts", out)
        self.assertIn("hours", out)
        self.assertAlmostEqual(out["ts"], now, delta=5.0)
        self.assertEqual(len(out["hours"]), 7)
        # Ascending order by hour_ts and exact counts
        got = {h: c for h, c in out["hours"]}
        self.assertEqual(got, expected)
        hour_keys = [h for h, _ in out["hours"]]
        self.assertEqual(hour_keys, sorted(hour_keys))
        for h in hour_keys:
            self.assertEqual(h % 3600, 0)

        # Verify SQLite uses idx_rssi_hist_ts
        conn = sqlite3.connect(db_path)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT CAST(ts / 3600 AS INTEGER) * 3600 AS hb, COUNT(*) "
            "FROM rssi_hist WHERE ts >= ? GROUP BY hb ORDER BY hb",
            (now - 8 * 86400,),
        ).fetchall()
        conn.close()
        plan_text = " ".join(str(r) for r in plan)
        self.assertIn("idx_rssi_hist_ts", plan_text)

    def test_fx_heat_bundle_empty_database(self):
        db_path = os.path.join(self.tmpdir, "rf_empty.db")
        _create_rssi_hist_db(db_path, [])
        deck_server.RFDB = db_path

        out = deck_server.fx_heat_bundle()
        self.assertIn("ts", out)
        self.assertEqual(out["hours"], [])

    def test_fx_heat_bundle_excludes_rows_older_than_8_days(self):
        now = time.time()
        base_hour = int(now // 3600) * 3600
        # Inside 8-day window: 7 days ago and 7d23h ago
        in_recent = base_hour - 7 * 86400
        in_edge = base_hour - 8 * 86400 + 7200  # 7d22h ago -> safely inside 8d
        # Outside 8-day window: 8d2h ago and 10d ago
        out_edge = base_hour - 8 * 86400 - 7200
        out_old = base_hour - 10 * 86400

        rows = [
            ("w:a", in_recent + 10, -55),
            ("w:b", in_recent + 20, -60),
            ("w:c", in_edge + 30, -65),
            ("w:d", out_edge + 10, -70),
            ("w:e", out_old + 10, -75),
        ]
        db_path = os.path.join(self.tmpdir, "rf_boundary.db")
        _create_rssi_hist_db(db_path, rows)
        deck_server.RFDB = db_path

        out = deck_server.fx_heat_bundle()
        got = {h: c for h, c in out["hours"]}
        self.assertEqual(got, {in_edge: 1, in_recent: 2})
        self.assertNotIn(out_edge, got)
        self.assertNotIn(out_old, got)

    def test_get_api_fx_heat_http_200_and_500(self):
        now = time.time()
        base_hour = int(now // 3600) * 3600
        db_path = os.path.join(self.tmpdir, "rf_http.db")
        _create_rssi_hist_db(
            db_path,
            [
                ("w:aa:bb:cc:dd:ee:01", base_hour - 86400 + 5, -52),
                ("w:aa:bb:cc:dd:ee:01", base_hour - 86400 + 65, -54),
                ("w:aa:bb:cc:dd:ee:02", base_hour + 10, -61),
            ],
        )
        deck_server.RFDB = db_path
        deck_server.AUTH_TOKEN = self.token

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/fx_heat",
                headers={"Authorization": f"Bearer {self.token}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "application/json")
                data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("ts", data)
            self.assertEqual(
                data["hours"],
                [[base_hour - 86400, 2], [base_hour, 1]],
            )

            # Point RFDB to missing path -> 500 JSON error
            deck_server.RFDB = os.path.join(self.tmpdir, "nonexistent.db")
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/fx_heat",
                headers={"Authorization": f"Bearer {self.token}"},
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req2, timeout=5)
            self.assertEqual(ctx.exception.code, 500)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertIsInstance(err_body, dict)
            self.assertIn("error", err_body)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestFxForensicsFrontend(unittest.TestCase):
    def test_strict_es5_syntax_in_fx_helpers(self):
        html = _read_index_html()
        fm_src = _extract_block(
            html, "function fm(){", "\nsetTimeout(function(){if(!document.hidden"
        )
        fx_src = _extract_block(
            html, "function fxDayOffset(", "\nvar _hudOccSlots="
        )
        refresh_src = _extract_block(
            html, "function refreshStaleEndpoints(", "\nfunction connect(){"
        )
        combined = "\n".join([fm_src, fx_src, refresh_src])
        for pat, desc in (
            (r"\bconst\b", "const keyword"),
            (r"\blet\b", "let keyword"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
        ):
            self.assertIsNone(
                re.search(pat, combined),
                f"Found non-ES5 {desc} in FX helpers",
            )

    def test_fx_day_offset_calendar_boundaries_and_dst(self):
        html = _read_index_html()
        fx_day_src = _extract_block(html, "function fxDayOffset(", "\nfunction drawFx2(){")

        script = f"""
{fx_day_src}
var res = {{}};
// 1. Same day, 23 hours earlier (23:30 vs 00:30 local) -> must be 0 (TODAY), not 1
var nowSameDay = new Date(2026, 5, 15, 23, 30, 0).getTime();
var earlySameDay = new Date(2026, 5, 15, 0, 30, 0).getTime();
res.sameDay23h = fxDayOffset(nowSameDay, earlySameDay);

// 2. Midnight boundary: 00:05 today vs 23:55 yesterday (10 min apart) -> must be 1 (-1D)
var afterMid = new Date(2026, 5, 15, 0, 5, 0).getTime();
var beforeMid = new Date(2026, 5, 14, 23, 55, 0).getTime();
res.midnightBoundary = fxDayOffset(afterMid, beforeMid);

// 3. 6 days ago -> 6 (-6D)
var sixDaysAgo = new Date(2026, 5, 9, 12, 0, 0).getTime();
res.sixDaysAgo = fxDayOffset(nowSameDay, sixDaysAgo);

// 4. Future sample -> negative
var future = new Date(2026, 5, 16, 1, 0, 0).getTime();
res.future = fxDayOffset(nowSameDay, future);

// 5. Spring-forward DST (America/Los_Angeles: 2026-03-08 is a 23-hour day)
var afterSpring = new Date(2026, 2, 9, 10, 0, 0).getTime();
var onSpringDay = new Date(2026, 2, 8, 1, 0, 0).getTime();
var beforeSpring = new Date(2026, 2, 7, 1, 0, 0).getTime();
res.dstSpring1d = fxDayOffset(afterSpring, onSpringDay);
res.dstSpring2d = fxDayOffset(afterSpring, beforeSpring);

// 6. Fall-back DST (America/Los_Angeles: 2026-11-01 is a 25-hour day)
var afterFall = new Date(2026, 10, 2, 10, 0, 0).getTime();
var onFallDay = new Date(2026, 10, 1, 1, 0, 0).getTime();
var beforeFall = new Date(2026, 9, 31, 1, 0, 0).getTime();
res.dstFall1d = fxDayOffset(afterFall, onFallDay);
res.dstFall2d = fxDayOffset(afterFall, beforeFall);

console.log(JSON.stringify(res));
"""
        out = _run_node(script, env_extra={"TZ": "America/Los_Angeles"})
        self.assertEqual(out["sameDay23h"], 0)
        self.assertEqual(out["midnightBoundary"], 1)
        self.assertEqual(out["sixDaysAgo"], 6)
        self.assertLess(out["future"], 0)
        self.assertEqual(out["dstSpring1d"], 1)
        self.assertEqual(out["dstSpring2d"], 2)
        self.assertEqual(out["dstFall1d"], 1)
        self.assertEqual(out["dstFall2d"], 2)

    def test_draw_fx2_60min_waterfall_7day_heatmap_and_hists_fallback(self):
        html = _read_index_html()
        fx_src = _extract_block(html, "function fxDayOffset(", "\nvar _hudOccSlots=")

        script = f"""
var NOW = new Date(2026, 5, 15, 22, 30, 0).getTime();
var M = {{
  wifi: [
    {{ bssid: "aa:bb:cc:dd:ee:01", mhz: 2412, rssi: -52 }}
  ]
}};
var HISTS = {{}};
var FX_HEAT = null;
var legendMaxCalls = [];
var A11Y = {{
  renderWfLegend: function() {{}},
  renderHeatLegend: function(m) {{ legendMaxCalls.push(m); }},
  rssiTier: function(v) {{ return {{ idx: v > -60 ? 3 : 2, height: 0.75 }}; }},
  getWfPattern: function() {{ return "#00d8b0"; }}
}};

function makeMockCanvas() {{
  var ops = [];
  var ctx = {{
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    textBaseline: "alphabetic",
    fillRect: function(x, y, w, h) {{ ops.push({{ op: "fillRect", x: x, y: y, w: w, h: h, fillStyle: this.fillStyle }}); }},
    strokeRect: function(x, y, w, h) {{ ops.push({{ op: "strokeRect", x: x, y: y, w: w, h: h }}); }},
    beginPath: function() {{}},
    moveTo: function() {{}},
    lineTo: function() {{}},
    stroke: function() {{}},
    fillText: function(txt, x, y) {{ ops.push({{ op: "fillText", txt: String(txt), x: x, y: y }}); }}
  }};
  return {{
    ops: ops,
    getContext: function() {{ return ctx; }}
  }};
}}

var wfCanvas = makeMockCanvas();
var heatCanvas = makeMockCanvas();
function $(id) {{
  if (id === "wf") return wfCanvas;
  if (id === "heat") return heatCanvas;
  return null;
}}

{fx_src}

// Populate 60 minutes of HISTS including samples in -60..-40 MIN range
var nowS = Math.floor(NOW / 1000);
HISTS["w:aa:bb:cc:dd:ee:01"] = [
  [nowS - 58 * 60, -68],
  [nowS - 45 * 60, -64],
  [nowS - 30 * 60, -58],
  [nowS - 10 * 60, -55]
];

// Populate FX_HEAT with 7 calendar days (TODAY through -6D) including a same-day sample 20h earlier
var hours = [];
// Same day at 02:00 (20.5h before 22:30) -> must land on row 0 (TODAY), hour 2
hours.push([Math.floor(new Date(2026, 5, 15, 2, 0, 0).getTime() / 1000), 17]);
// Days -1D through -6D at hour 14
for (var d = 1; d <= 6; d++) {{
  var t = Math.floor(new Date(2026, 5, 15 - d, 14, 0, 0).getTime() / 1000);
  hours.push([t, 10 + d]);
}}
// Day -7D -> must be excluded (dd=7 > 6)
hours.push([Math.floor(new Date(2026, 5, 8, 14, 0, 0).getTime() / 1000), 99]);

FX_HEAT = {{ ts: nowS, hours: hours }};
drawFx2();

// Check #wf bars: bars drawn with #00d8b0; x coordinate for -58 min is near left edge (< 100px)
var wfBars = wfCanvas.ops.filter(function(o) {{ return o.op === "fillRect" && o.fillStyle === "#00d8b0"; }});
var wfMinX = wfBars.reduce(function(acc, o) {{ return Math.min(acc, o.x); }}, 9999);

// Check #heat cell text labels mapped to (row, col)
var labW = 58, cw = (1660 - labW) / 24, chh = 160 / 7;
var heatCells = {{}};
heatCanvas.ops.forEach(function(o) {{
  if (o.op === "fillText" && /^\\d+$/.test(o.txt)) {{
    var row = Math.floor(o.y / chh);
    var col = Math.floor((o.x - labW) / cw);
    heatCells[row + "_" + col] = Number(o.txt);
  }}
}});

// Now test fallback when FX_HEAT is null (using HISTS with a same-day sample 18h earlier)
FX_HEAT = null;
heatCanvas.ops.length = 0;
var earlyTodayS = Math.floor(new Date(2026, 5, 15, 4, 15, 0).getTime() / 1000);
HISTS["w:aa:bb:cc:dd:ee:01"].push([earlyTodayS, -70]);
drawFx2();

var fallbackCells = {{}};
heatCanvas.ops.forEach(function(o) {{
  if (o.op === "fillText" && /^\\d+$/.test(o.txt)) {{
    var row = Math.floor(o.y / chh);
    var col = Math.floor((o.x - labW) / cw);
    fallbackCells[row + "_" + col] = Number(o.txt);
  }}
}});

console.log(JSON.stringify({{
  wfBarCount: wfBars.length,
  wfMinX: wfMinX,
  heatCells: heatCells,
  legendMaxFirst: legendMaxCalls[0],
  fallbackCells: fallbackCells
}}));
"""
        out = _run_node(script, env_extra={"TZ": "America/Los_Angeles"})
        # 4 historical minutes (-58, -45, -30, -10) + buck[0] (current rssi) = 5 bars
        self.assertEqual(out["wfBarCount"], 5)
        # -58 min bar should be near the left edge of the 1660px canvas (within -60..-40 MIN)
        self.assertLess(out["wfMinX"], 100)
        # All 7 days populated: TODAY hour 2 = 17, -1D..-6D hour 14 = 11..16, -7D excluded
        expected_cells = {
            "0_2": 17,
            "1_14": 11,
            "2_14": 12,
            "3_14": 13,
            "4_14": 14,
            "5_14": 15,
            "6_14": 16,
        }
        self.assertEqual(out["heatCells"], expected_cells)
        self.assertEqual(out["legendMaxFirst"], 17)
        # Fallback: 04:15 sample (18h+ earlier on same day) lands on row 0 (TODAY), col 4
        self.assertEqual(out["fallbackCells"].get("0_4"), 1)
        # No sample should have shifted to -1D
        self.assertFalse(any(k.startswith("1_") for k in out["fallbackCells"]))

    def test_fx_view_fetches_60m_hists_and_fx_heat_without_duplicates(self):
        html = _read_index_html()
        globals_src = _extract_block(html, "var WATCH={},", "\nvar INS=")
        fm_src = _extract_block(
            html, "function fm(){", "\nsetTimeout(function(){if(!document.hidden"
        )
        nav_src = _extract_block(
            html, "function refreshStaleEndpoints(", "\nfunction connect(){"
        )

        script = f"""
var nowMs = 1766000000000;
Date.now = function() {{ return nowMs; }};
var VIEW = "hud";
var M = null;
var HUD_RAF = 1;
var _LAST_FETCH = {{}};
function _isStale(k, ms) {{ return !_LAST_FETCH[k] || (Date.now() - _LAST_FETCH[k] >= ms); }}
var document = {{
  hidden: false,
  querySelectorAll: function() {{ return []; }}
}};
var drawFx2Calls = 0;
function drawFx2() {{ drawFx2Calls++; }}
function drawSigLab() {{}}
function drawVault() {{}}
function loadExports() {{ _LAST_FETCH.exports = Date.now(); }}
function renderActiveView() {{}}
function render() {{}}
function fetchEST() {{}}
function fetchINS() {{}}
function fetchHist() {{}}
function drawHeat() {{}}
function drawFP() {{}}
function drawLTETruth() {{}}
function drawFPProv() {{}}
function drawPresLedger() {{}}
function drawACTLog() {{}}
function loadField() {{}}
function loadPres() {{}}
function loadGraph() {{}}
function openDrawer() {{}}
function $(id) {{ return {{ style: {{ display: "none" }} }}; }}

var fetchLog = [];
var pending = [];
function fetch(url) {{
  fetchLog.push(url);
  return new Promise(function(resolve) {{
    pending.push({{ url: url, resolve: resolve }});
  }});
}}
function flush() {{
  return new Promise(function(r) {{ setImmediate(r); }})
    .then(function() {{ return new Promise(function(r) {{ setImmediate(r); }}); }});
}}
function resolveAll() {{
  while (pending.length) {{
    var p = pending.shift();
    if (p.url.indexOf("/api/meta") === 0) {{
      p.resolve({{ ok: true, json: function() {{ return Promise.resolve({{ watch: [], occ: {{}}, presence_1h: 0 }}); }} }});
    }} else if (p.url.indexOf("/api/fx_heat") === 0) {{
      p.resolve({{ ok: true, json: function() {{ return Promise.resolve({{ ts: 1766000000, hours: [[1765998000, 5]] }}); }} }});
    }} else {{
      p.resolve({{ ok: true, json: function() {{ return Promise.resolve({{ "w:a": [[1765999900, -50]] }}); }} }});
    }}
  }}
}}

{globals_src}
{fm_src}
{nav_src}

(async function() {{
  // 1. Initial fm() on HUD fetches default /api/hists (40m)
  fm();
  resolveAll();
  await flush();
  var hudUrls = fetchLog.slice();
  var minsAfterHud = HISTS_MINS;

  // 2. Switch to FX -> fetches /api/hists?mins=60 ONCE and /api/fx_heat ONCE
  fetchLog.length = 0;
  drawFx2Calls = 0;
  setView("fx");
  var fxTriggeredUrls = fetchLog.slice();
  resolveAll();
  await flush();
  var minsAfterFx = HISTS_MINS;
  var hasFxHeat = !!(FX_HEAT && FX_HEAT.hours && FX_HEAT.hours.length === 1);
  var hasLastFxHeat = typeof _LAST_FETCH.fxHeat === "number";
  var drawCallsAfterFx = drawFx2Calls;

  // 3. Immediate refreshStaleEndpoints("fx") while fresh -> no extra fetches
  fetchLog.length = 0;
  refreshStaleEndpoints("fx");
  var freshRefreshUrls = fetchLog.slice();

  // 4. Advance clock 65s -> refreshStaleEndpoints("fx") refreshes both fm() and fetchFxHeat()
  nowMs += 65000;
  fetchLog.length = 0;
  refreshStaleEndpoints("fx");
  var staleRefreshUrls = fetchLog.slice();

  console.log(JSON.stringify({{
    hudUrls: hudUrls,
    minsAfterHud: minsAfterHud,
    fxTriggeredUrls: fxTriggeredUrls,
    minsAfterFx: minsAfterFx,
    hasFxHeat: hasFxHeat,
    hasLastFxHeat: hasLastFxHeat,
    drawCallsAfterFx: drawCallsAfterFx,
    freshRefreshUrls: freshRefreshUrls,
    staleRefreshUrls: staleRefreshUrls
  }}));
}})();
"""
        out = _run_node(script)
        self.assertIn("/api/hists", out["hudUrls"])
        self.assertNotIn("/api/hists?mins=60", out["hudUrls"])
        self.assertEqual(out["minsAfterHud"], 40)

        self.assertEqual(out["fxTriggeredUrls"].count("/api/hists?mins=60"), 1)
        self.assertEqual(out["fxTriggeredUrls"].count("/api/fx_heat"), 1)
        self.assertEqual(out["minsAfterFx"], 60)
        self.assertTrue(out["hasFxHeat"])
        self.assertTrue(out["hasLastFxHeat"])
        # 1 initial drawFx2() on setView + 1 on /api/hists?mins=60 + 1 on /api/fx_heat
        self.assertGreaterEqual(out["drawCallsAfterFx"], 3)

        self.assertEqual(out["freshRefreshUrls"], [])
        self.assertIn("/api/hists?mins=60", out["staleRefreshUrls"])
        self.assertIn("/api/fx_heat", out["staleRefreshUrls"])


if __name__ == "__main__":
    unittest.main()
