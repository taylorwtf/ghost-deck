"""Regression tests for flushing HUD scope peak-hold and ridge buffers on Time Machine transitions."""

import functools
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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


def _extract_function_body(src, func_sig):
    start = src.index(func_sig)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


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


class TestHudScopeTmResetStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.tm_block = _extract_js_block(
            cls.html, "var TM_HISTS=null;", "var _renderCons=null"
        )
        cls.reset_body = _extract_function_body(
            cls.html, "function resetHudScopeHistory()"
        )

    def test_reset_helper_is_strict_es5_and_in_place(self):
        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\.\.\.", "ES6 spread/rest"),
        ]
        for name, snippet in (
            ("resetHudScopeHistory", self.reset_body),
            ("tm_block", self.tm_block),
        ):
            for pat, desc in forbidden:
                self.assertIsNone(
                    re.search(pat, snippet),
                    f"Found non-ES5 syntax ({desc}) in {name}",
                )

        # Must zero in place without reallocating typed arrays or offscreen canvas
        self.assertNotIn("new Float32Array", self.reset_body)
        self.assertNotIn("new Array", self.reset_body)
        self.assertNotIn("createElement", self.reset_body)
        self.assertIn("HUD_PK", self.reset_body)
        self.assertIn("HUD_R", self.reset_body)
        self.assertIn("HUD_RIDGE_ACC=HUD_RIDGE_STEP_MS", self.reset_body)
        self.assertIn("HUD_SLEEP_DIRTY=true", self.reset_body)
        self.assertIn("HUD_WF", self.reset_body)
        self.assertIn('getContext("2d")', self.reset_body)
        self.assertIn('fillStyle="#000000"', self.reset_body)
        self.assertIn("fillRect(0,0,HUD_WF.width,HUD_WF.height)", self.reset_body)
        self.assertIn(
            'HUD_WF_TS=(typeof performance!=="undefined"&&performance&&typeof performance.now==="function")?performance.now():Date.now()',
            self.reset_body,
        )

        # Verify Node.js parses both blocks cleanly
        res = _run_node(
            "new Function("
            + json.dumps(self.tm_block)
            + "); new Function("
            + json.dumps("function resetHudScopeHistory()" + self.reset_body)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

    def test_tm_block_guards_all_reset_calls(self):
        # Every reference to resetHudScopeHistory inside tm_block must be typeof-guarded
        calls = re.findall(r"resetHudScopeHistory\s*\(\s*\)", self.tm_block)
        guarded = re.findall(
            r'typeof\s+resetHudScopeHistory\s*===\s*"function"\s*\)\s*resetHudScopeHistory\s*\(\s*\)',
            self.tm_block,
        )
        self.assertGreaterEqual(
            len(calls), 3, "Expected guarded reset calls in tmSet, deep-hist .then, and tmLive"
        )
        self.assertEqual(
            len(calls),
            len(guarded),
            "All resetHudScopeHistory() calls in tm_block must be guarded with typeof",
        )


class TestHudScopeTmResetNode(unittest.TestCase):
    def test_tm_transitions_and_deep_history_trigger_reset_only_on_discontinuities(self):
        html = _read_index_html()
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
        script = f"""
var NOW_MS = 1766000000000;
Date.now = function() {{ return NOW_MS; }};
var VIEW = "hud";
var M = {{ state: {{}}, watchdog: {{ alerts: [] }} }};
var HISTS = {{}};
var HISTS_REV = 0;
var events = [];
function render() {{ events.push("render"); }}
function resetHudScopeHistory() {{ events.push("reset"); }}

var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{
      id: id,
      style: {{ display: "" }},
      textContent: id === "tmpb" ? "PLAY" : (id === "tmv" ? "LIVE" : ""),
      value: 0,
      attrs: {{}},
      setAttribute: function(k, v) {{ this.attrs[k] = v; }},
      click: function() {{ if (typeof this.onclick === "function") this.onclick.call(this); }}
    }};
  }}
  return domNodes[id];
}}

var pendingResolve = null;
function fetch() {{
  return new Promise(function(resolve) {{ pendingResolve = resolve; }});
}}

var nextTimerId = 1;
var activeIntervals = {{}};
function setInterval(fn, ms) {{
  var id = nextTimerId++;
  activeIntervals[id] = {{ fn: fn, ms: ms }};
  return id;
}}
function clearInterval(id) {{ delete activeIntervals[id]; }}
function tickInterval() {{
  var ids = Object.keys(activeIntervals);
  for (var i = 0; i < ids.length; i++) {{
    if (activeIntervals[ids[i]]) activeIntervals[ids[i]].fn();
  }}
}}

{tm_block}

function takeEvents() {{ var out = events.slice(); events = []; return out; }}

// 1. Redundant LIVE -> LIVE via tmLive() and tmSet(0) must NOT reset
tmLive();
var liveRedundant1 = takeEvents();
tmSet(0);
var liveRedundant2 = takeEvents();

// 2. LIVE -> REPLAY (-60m) must reset before render
tmSet(60);
var liveToReplay = takeEvents();

// 3. Same timestamp in REPLAY (no time change, same minAgo) must NOT reset
tmSet(60);
var sameReplayTs = takeEvents();

// 4. Scrub to different timestamp (-120m) must reset
tmSet(120);
var scrubTo120 = takeEvents();

// 5. Deep history .then resolves: must reset before render
pendingResolve({{ ok: true, json: function() {{ return Promise.resolve({{ "w:aa": [[NOW_MS/1000 - 7200, -50]] }}); }} }});
setTimeout(function() {{
  var deepHistLoaded = takeEvents();

  // 6. Continuous PLAY ticks while already in REPLAY must NOT reset
  $("tmpb").click();
  tickInterval();
  var playStep1 = takeEvents();
  tickInterval();
  var playStep2 = takeEvents();

  // 7. REPLAY -> LIVE via tmLive() must reset once
  tmLive();
  var replayToLive = takeEvents();

  // 8. Redundant tmLive() while LIVE must NOT reset
  tmLive();
  var liveRedundant3 = takeEvents();

  // 9. REPLAY -> LIVE via tmSet(0) must reset once
  tmSet(30);
  takeEvents();
  tmSet(0);
  var replayToLiveZero = takeEvents();

  // 10. PLAY started from LIVE: tick 1 (LIVE -> REPLAY) resets once, subsequent ticks do NOT reset
  $("tmpb").click();
  tickInterval();
  var livePlayTick1 = takeEvents();
  tickInterval();
  var livePlayTick2 = takeEvents();
  tickInterval();
  var livePlayTick3 = takeEvents();
  tmLive();
  var livePlayExit = takeEvents();

  console.log(JSON.stringify({{
    liveRedundant1: liveRedundant1,
    liveRedundant2: liveRedundant2,
    liveToReplay: liveToReplay,
    sameReplayTs: sameReplayTs,
    scrubTo120: scrubTo120,
    deepHistLoaded: deepHistLoaded,
    playStep1: playStep1,
    playStep2: playStep2,
    replayToLive: replayToLive,
    liveRedundant3: liveRedundant3,
    replayToLiveZero: replayToLiveZero,
    livePlayTick1: livePlayTick1,
    livePlayTick2: livePlayTick2,
    livePlayTick3: livePlayTick3,
    livePlayExit: livePlayExit
  }}));
}}, 10);
"""
        res = _run_node(script)
        self.assertEqual(res["liveRedundant1"], ["render"])
        self.assertEqual(res["liveRedundant2"], ["render"])
        self.assertEqual(res["liveToReplay"], ["reset", "render"])
        self.assertEqual(res["sameReplayTs"], ["render"])
        self.assertEqual(res["scrubTo120"], ["reset", "render"])
        self.assertEqual(res["deepHistLoaded"], ["reset", "render"])
        self.assertEqual(res["playStep1"], ["render"])
        self.assertEqual(res["playStep2"], ["render"])
        self.assertEqual(res["replayToLive"], ["reset", "render"])
        self.assertEqual(res["liveRedundant3"], ["render"])
        self.assertEqual(res["replayToLiveZero"], ["reset", "render"])
        self.assertEqual(res["livePlayTick1"], ["reset", "render"])
        self.assertEqual(res["livePlayTick2"], ["render"])
        self.assertEqual(res["livePlayTick3"], ["render"])
        self.assertEqual(res["livePlayExit"], ["reset", "render"])

    def test_reset_helper_handles_null_canvas_and_null_context(self):
        html = _read_index_html()
        reset_body = _extract_function_body(html, "function resetHudScopeHistory()")
        script = f"""
var NOW_MS = 1766000055555;
Date.now = function() {{ return NOW_MS; }};
var performance = {{ now: function() {{ return NOW_MS; }} }};
var HUD_PK = [50, 60];
var HUD_R = [[10, 20]];
var HUD_RIDGE_ACC = 0;
var HUD_RIDGE_STEP_MS = 1000 / 15;
var HUD_SLEEP_DIRTY = false;
var HUD_WF = null;
var HUD_WF_TS = 123;

function resetHudScopeHistory(){reset_body}

// 1. HUD_WF === null (e.g., scrubbing before HUD tab opened)
resetHudScopeHistory();
var afterNullCanvas = {{
  pk0: HUD_PK[0],
  r0: HUD_R[0][0],
  wfTs: HUD_WF_TS
}};

// 2. HUD_WF exists but getContext("2d") returns null
NOW_MS += 1000;
HUD_WF = {{ width: 1818, height: 70, getContext: function() {{ return null; }} }};
HUD_WF_TS = 0;
resetHudScopeHistory();
var afterNullCtx = {{
  wfTs: HUD_WF_TS
}};

// 3. HUD_WF with working 2D context clears exact canvas dimensions in place
NOW_MS += 1000;
var ops = [];
HUD_WF = {{
  width: 1818,
  height: 70,
  getContext: function(kind) {{
    ops.push(["getContext", kind]);
    return {{
      fillStyle: "",
      fillRect: function(x, y, w, h) {{
        ops.push(["fillRect", this.fillStyle, x, y, w, h]);
      }}
    }};
  }}
}};
resetHudScopeHistory();
console.log(JSON.stringify({{
  afterNullCanvas: afterNullCanvas,
  afterNullCtx: afterNullCtx,
  afterValidCtxTs: HUD_WF_TS,
  ops: ops
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["afterNullCanvas"], {"pk0": 0, "r0": 0, "wfTs": 1766000055555})
        self.assertEqual(res["afterNullCtx"], {"wfTs": 1766000056555})
        self.assertEqual(res["afterValidCtxTs"], 1766000057555)
        self.assertEqual(
            res["ops"],
            [
                ["getContext", "2d"],
                ["fillRect", "#000000", 0, 0, 1818, 70],
            ],
        )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeTmResetBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_hud_page(self, deep_hists=None):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        if deep_hists is not None:
            def _handle_hists(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(deep_hists),
                )

            page.route("**/api/hists*", _handle_hists)

        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(250)
        page.locator("#enterB").click()
        page.wait_for_timeout(350)
        return ctx, page, errors

    def test_scrub_to_quiet_replay_flushes_peaks_and_ridges_in_place(self):
        ctx, page, errors = self._open_hud_page(deep_hists={})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        var tSec = simNow / 1000;
                        window.HISTS = {};
                        window.M = {
                            state: {},
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:00:00:01", ssid: "HOT_2G", mhz: 2437, chan: 6, rssi: -22, first: tSec - 60, last: tSec },
                                { bssid: "aa:bb:cc:00:00:02", ssid: "HOT_5G", mhz: 5240, chan: 48, rssi: -28, first: tSec - 60, last: tSec }
                            ],
                            lte: []
                        };
                        window.render();
                        // Drive 15 frames (~1.0s) in LIVE mode to saturate HUD_PK and all 8 HUD_R slices
                        window.HUD_LAST_TS = 0;
                        for (var f = 0; f < 16; f++) {
                            simNow += 70;
                            window.hudScopeLoop();
                        }
                        var liveMaxPk = Math.max.apply(null, window.HUD_PK);
                        var liveMaxRBack = Math.max.apply(null, Array.prototype.slice.call(window.HUD_R[5]));
                        var slicesBefore = window.HUD_R.slice();

                        // Scrub to quiet -60m timestamp
                        window.tmSet(60);
                        // Immediately after tmSet (before next frame): all buffers zeroed and ridge acc armed
                        var immediateMaxPk = Math.max.apply(null, window.HUD_PK);
                        var immediateMaxR0 = Math.max.apply(null, Array.prototype.slice.call(window.HUD_R[0]));
                        var armedAcc = window.HUD_RIDGE_ACC;

                        // Advance 1 frame (+16ms) so hudScopeLoop runs once
                        simNow += 16;
                        window.hudScopeLoop();
                        var afterFrameMaxPk = Math.max.apply(null, window.HUD_PK);
                        var afterFrameR0Max = Math.max.apply(null, Array.prototype.slice.call(window.HUD_R[0]));
                        var afterFrameR0Min = Math.min.apply(null, Array.prototype.slice.call(window.HUD_R[0]));
                        var backSlicesMax = 0;
                        for (var r = 1; r < window.HUD_R.length; r++) {
                            var rowMax = Math.max.apply(null, Array.prototype.slice.call(window.HUD_R[r]));
                            if (rowMax > backSlicesMax) backSlicesMax = rowMax;
                        }
                        var allRecycled = window.HUD_R.length === window.HUD_SLICES && window.HUD_R.every(function(sl) {
                            return (sl instanceof Float32Array) && slicesBefore.indexOf(sl) !== -1;
                        });
                        var capsAbove14 = window.HUD_PK.filter(function(v) { return v > 14; }).length;

                        return {
                            liveMaxPk: liveMaxPk,
                            liveMaxRBack: liveMaxRBack,
                            immediateMaxPk: immediateMaxPk,
                            immediateMaxR0: immediateMaxR0,
                            armedAcc: armedAcc,
                            ridgeStep: window.HUD_RIDGE_STEP_MS,
                            afterFrameMaxPk: afterFrameMaxPk,
                            afterFrameR0Max: afterFrameR0Max,
                            afterFrameR0Min: afterFrameR0Min,
                            backSlicesMax: backSlicesMax,
                            allRecycled: allRecycled,
                            capsAbove14: capsAbove14,
                            hudConsLen: window.HUD_CONS.length
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreater(res["liveMaxPk"], 80.0)
            self.assertGreater(res["liveMaxRBack"], 80.0)
            self.assertEqual(res["immediateMaxPk"], 0.0)
            self.assertEqual(res["immediateMaxR0"], 0.0)
            self.assertAlmostEqual(res["armedAcc"], res["ridgeStep"], places=4)
            self.assertEqual(res["hudConsLen"], 0)
            self.assertEqual(res["capsAbove14"], 0)
            self.assertLess(res["afterFrameMaxPk"], 5.0)
            # Front ridge immediately re-seeded with thermal noise floor (> 1.0, < 5.0)
            self.assertGreater(res["afterFrameR0Min"], 1.0)
            self.assertLess(res["afterFrameR0Max"], 5.0)
            # All 7 historical slices remain zeroed (no stale ridges)
            self.assertEqual(res["backSlicesMax"], 0.0)
            self.assertTrue(res["allRecycled"])
        finally:
            ctx.close()

    def test_play_step_isolation_and_return_to_live(self):
        ctx, page, errors = self._open_hud_page(deep_hists={})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        var tSec = simNow / 1000;
                        // Three distinct emitters in different bands:
                        // - LIVE: wifi 2.4G (-20 dBm), LTE & 5G quiet (-105 dBm)
                        // - -10m: LTE B2 1960 MHz (-25 dBm), 2.4G & 5G quiet (-105 dBm)
                        // - -12m (+2m PLAY step): wifi 5G 5745 MHz (-25 dBm), LTE & 2.4G quiet (-105 dBm)
                        // - -14m (+2m PLAY step): all quiet (-105 dBm)
                        window.M = {
                            state: {
                                lte_cells: [{ pci: 101, earfcn: 900, rsrp: -105, t: tSec }]
                            },
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:00:00:11", ssid: "LIVE_2G", mhz: 2437, chan: 6, rssi: -20, first: tSec - 1200, last: tSec },
                                { bssid: "aa:bb:cc:00:00:22", ssid: "PAST_5G", mhz: 5745, chan: 149, rssi: -105, first: tSec - 1200, last: tSec }
                            ]
                        };
                        var histData = {
                            "c:101": [[tSec - 600, -25], [tSec - 720, -105], [tSec - 840, -105]],
                            "w:aa:bb:cc:00:00:22": [[tSec - 600, -105], [tSec - 720, -25], [tSec - 840, -105]],
                            "w:aa:bb:cc:00:00:11": [[tSec, -20], [tSec - 600, -105], [tSec - 720, -105], [tSec - 840, -105]]
                        };
                        window.HISTS = histData;
                        window.TM_HISTS = histData;
                        window.TM.deep = true;

                        var binLte = window.hudMapBin(1960, "LTE CELL");
                        var bin2g = window.hudMapBin(2437, "WIFI BSS");
                        var bin5g = window.hudMapBin(5745, "WIFI BSS");

                        function stepFrames(n) {
                            for (var f = 0; f < n; f++) {
                                simNow += 70;
                                window.hudScopeLoop();
                            }
                        }

                        function sampleBands() {
                            return {
                                lte: window.HUD_PK[binLte],
                                g2: window.HUD_PK[bin2g],
                                g5: window.HUD_PK[bin5g]
                            };
                        }

                        // LIVE
                        window.render();
                        stepFrames(4);
                        var atLive = sampleBands();

                        // Step 1: -10m (only LTE hot; 2.4G LIVE peak must be flushed)
                        window.tmSet(10);
                        window.TM_HISTS = histData;
                        window.TM.deep = true;
                        stepFrames(1);
                        var at10m = sampleBands();

                        // Step 2: -12m (+2m PLAY step: only 5G hot; -10m LTE peak must be flushed)
                        window.tmSet(12);
                        stepFrames(1);
                        var at12m = sampleBands();

                        // Step 3: -14m (+2m PLAY step: all quiet; -12m 5G peak must be flushed)
                        window.tmSet(14);
                        stepFrames(1);
                        var at14m = sampleBands();

                        // Return to LIVE via tmLive() from -12m (where 5G was hot)
                        window.tmSet(12);
                        stepFrames(2);
                        window.tmLive();
                        stepFrames(1);
                        var backToLive = sampleBands();

                        return {
                            atLive: atLive,
                            at10m: at10m,
                            at12m: at12m,
                            at14m: at14m,
                            backToLive: backToLive
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            # LIVE: 2.4G hot
            self.assertGreater(res["atLive"]["g2"], 80.0)
            # -10m: LTE hot, 2.4G flushed
            self.assertGreater(res["at10m"]["lte"], 75.0)
            self.assertLess(res["at10m"]["g2"], 14.0)
            # -12m: 5G hot, LTE flushed
            self.assertGreater(res["at12m"]["g5"], 75.0)
            self.assertLess(res["at12m"]["lte"], 14.0)
            # -14m: quiet, 5G flushed
            self.assertLess(res["at14m"]["lte"], 14.0)
            self.assertLess(res["at14m"]["g2"], 14.0)
            self.assertLess(res["at14m"]["g5"], 14.0)
            # Back to LIVE: 2.4G restored, 5G replay peak flushed
            self.assertGreater(res["backToLive"]["g2"], 80.0)
            self.assertLess(res["backToLive"]["g5"], 14.0)
        finally:
            ctx.close()

    def test_continuous_live_decay_and_off_tab_scrub(self):
        ctx, page, errors = self._open_hud_page(deep_hists={})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        window.HUD_CONS = [];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.hudScopeLoop(); // prime HUD_LAST_TS
                        for (var b = 0; b < window.HUD_BINS; b++) window.HUD_PK[b] = 80.0;

                        // Redundant tmLive() and tmSet(0) while already LIVE must NOT flush HUD_PK
                        window.tmLive();
                        window.tmSet(0);
                        var pkAfterRedundantLive = window.HUD_PK[0];

                        // Continuous LIVE decay over 1.0s (20 frames * 50ms): 4.8 * 1.0 = 4.80
                        for (var f = 0; f < 20; f++) {
                            simNow += 50;
                            window.hudScopeLoop();
                        }
                        var pkAfter1sDecay = window.HUD_PK[0];

                        // Switch away from HUD tab, seed stale peaks, scrub while off-tab, return to HUD
                        for (var b2 = 0; b2 < window.HUD_BINS; b2++) window.HUD_PK[b2] = 90.0;
                        for (var r = 0; r < window.HUD_R.length; r++) window.HUD_R[r][10] = 90.0;
                        window.VIEW = "map";
                        window.hudScopeLoop(); // stops rAF and clears accumulators
                        window.tmSet(60);
                        var offTabMaxPk = Math.max.apply(null, window.HUD_PK);
                        var offTabMaxR = Math.max.apply(null, Array.prototype.slice.call(window.HUD_R[0]));
                        window.VIEW = "hud";
                        simNow += 16;
                        window.hudScopeLoop();
                        var afterReturnMaxPk = Math.max.apply(null, window.HUD_PK);

                        return {
                            pkAfterRedundantLive: pkAfterRedundantLive,
                            pkAfter1sDecay: pkAfter1sDecay,
                            offTabMaxPk: offTabMaxPk,
                            offTabMaxR: offTabMaxR,
                            afterReturnMaxPk: afterReturnMaxPk
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertAlmostEqual(res["pkAfterRedundantLive"], 80.0, delta=0.01)
            self.assertAlmostEqual(res["pkAfter1sDecay"], 75.2, delta=0.05)
            self.assertEqual(res["offTabMaxPk"], 0.0)
            self.assertEqual(res["offTabMaxR"], 0.0)
            self.assertLess(res["afterReturnMaxPk"], 5.0)
        finally:
            ctx.close()

    def test_tm_scrub_and_return_to_live_clears_hud_wf_canvas(self):
        ctx, page, errors = self._open_hud_page(deep_hists={})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        var tSec = simNow / 1000;
                        window.VIEW = "hud";
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HISTS = {};
                        window.M = {
                            state: {},
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:00:00:01", ssid: "HOT_2G", mhz: 2437, chan: 6, rssi: -22, first: tSec - 60, last: tSec },
                                { bssid: "aa:bb:cc:00:00:02", ssid: "HOT_5G", mhz: 5240, chan: 48, rssi: -28, first: tSec - 60, last: tSec }
                            ],
                            lte: []
                        };
                        window.render();
                        window.hudScopeLoop();

                        var wfCanvasBefore = window.HUD_WF;
                        var wfCtx = wfCanvasBefore.getContext("2d");
                        var scopeCanvas = document.getElementById("hudScopeC");
                        var scopeCtx = scopeCanvas.getContext("2d");
                        var pL = window.HUD_SCOPE_PLOT.pL;
                        var SH = window.HUD_SCOPE_PLOT.SH;
                        var wfW = wfCanvasBefore.width;
                        var wfH = wfCanvasBefore.height;

                        function countNonBlack(canvasCtx, x0, y0, w, h) {
                            var data = canvasCtx.getImageData(x0, y0, w, h).data;
                            var count = 0;
                            for (var p = 0; p < data.length; p += 4) {
                                if (data[p] !== 0 || data[p + 1] !== 0 || data[p + 2] !== 0) {
                                    count++;
                                }
                            }
                            return count;
                        }

                        // Drive LIVE frames so HUD_WF paints emitter bands
                        window.HUD_WF_TS = simNow;
                        for (var f = 0; f < 6; f++) {
                            simNow += 200;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var liveWfNonBlack = countNonBlack(wfCtx, pL, 0, wfW - pL, wfH);

                        // Redundant tmLive() and tmSet(0) while LIVE must NOT clear HUD_WF
                        window.tmLive();
                        window.tmSet(0);
                        var afterRedundantLiveNonBlack = countNonBlack(wfCtx, pL, 0, wfW - pL, wfH);

                        // Scrub to quiet -60m (PAUSED): HUD_WF must clear to #000000 in place
                        window.tmSet(60);
                        var sameCanvasAfterTmSet = (window.HUD_WF === wfCanvasBefore);
                        var wfTsAfterTmSet = window.HUD_WF_TS;
                        var expectedTsAfterTmSet = simNow;
                        var immediateTmSetNonBlack = countNonBlack(wfCtx, 0, 0, wfW, wfH);

                        // Run 5 paused frames; HUD_WF and #hudScopeC waterfall region must stay clean
                        for (var p = 0; p < 5; p++) {
                            simNow += 200;
                            window.hudScopeLoop();
                        }
                        var pausedWfNonBlack = countNonBlack(wfCtx, 0, 0, wfW, wfH);
                        // Sample interior of Band B waterfall on #hudScopeC (avoiding band divider lines)
                        var sdpr = (typeof scopeCanvas._dpr === "number" && scopeCanvas._dpr > 0) ? scopeCanvas._dpr : 1;
                        var pW = window.HUD_SCOPE_PLOT.pR - pL;
                        var bandBX = Math.round((pL + pW * 0.30) * sdpr);
                        var bandBW = Math.max(10, Math.round((pW * 0.22) * sdpr));
                        var bandBY = Math.round((SH + 2) * sdpr);
                        var bandBH = Math.max(1, Math.round(wfH * sdpr));
                        var pausedScopeBandBNonBlack = countNonBlack(scopeCtx, bandBX, bandBY, bandBW, bandBH);

                        // Paint a replay band in PLAY mode, verify continuous PLAY tick preserves HUD_WF, then return to LIVE via tmLive()
                        window.TM.play = true;
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:00:00:02", id: "REPLAY_5G", type: "WIFI BSS", mhz: 5240, sig: -25 }
                        ];
                        var wfStepMs = Math.ceil(10000 / Math.max(1, wfH));
                        window.HUD_WF_TS = simNow;
                        simNow += Math.max(300, wfStepMs);
                        window.hudScopeLoop();
                        var replayWfNonBlack = countNonBlack(wfCtx, pL, 0, wfW - pL, wfH);
                        window.tmSet(58, true);
                        var replayAfterPlayTickNonBlack = countNonBlack(wfCtx, pL, 0, wfW - pL, wfH);

                        // Return to LIVE: HUD_WF clears to #000000 in place and resets HUD_WF_TS
                        window.lastMsg = simNow;
                        window.tmLive();
                        var sameCanvasAfterTmLive = (window.HUD_WF === wfCanvasBefore);
                        var wfTsAfterTmLive = window.HUD_WF_TS;
                        var expectedTsAfterTmLive = simNow;
                        var immediateTmLiveNonBlack = countNonBlack(wfCtx, 0, 0, wfW, wfH);

                        // Next 16ms frame after tmLive() must NOT burst-scroll stale or new rows
                        simNow += 16;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var after16msLiveNonBlack = countNonBlack(wfCtx, 0, 0, wfW, wfH);

                        // Edge case: HUD_WF === null when scrubbing before HUD init must not throw
                        window.HUD_WF = null;
                        window.tmSet(30);
                        var nullCanvasResetOk = (window.HUD_WF === null && window.HUD_WF_TS === simNow);

                        return {
                            liveWfNonBlack: liveWfNonBlack,
                            afterRedundantLiveNonBlack: afterRedundantLiveNonBlack,
                            sameCanvasAfterTmSet: sameCanvasAfterTmSet,
                            wfTsAfterTmSet: wfTsAfterTmSet,
                            expectedTsAfterTmSet: expectedTsAfterTmSet,
                            immediateTmSetNonBlack: immediateTmSetNonBlack,
                            pausedWfNonBlack: pausedWfNonBlack,
                            pausedScopeBandBNonBlack: pausedScopeBandBNonBlack,
                            replayWfNonBlack: replayWfNonBlack,
                            replayAfterPlayTickNonBlack: replayAfterPlayTickNonBlack,
                            sameCanvasAfterTmLive: sameCanvasAfterTmLive,
                            wfTsAfterTmLive: wfTsAfterTmLive,
                            expectedTsAfterTmLive: expectedTsAfterTmLive,
                            immediateTmLiveNonBlack: immediateTmLiveNonBlack,
                            after16msLiveNonBlack: after16msLiveNonBlack,
                            nullCanvasResetOk: nullCanvasResetOk
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreater(res["liveWfNonBlack"], 0)
            self.assertEqual(res["afterRedundantLiveNonBlack"], res["liveWfNonBlack"])
            self.assertTrue(res["sameCanvasAfterTmSet"])
            self.assertEqual(res["wfTsAfterTmSet"], res["expectedTsAfterTmSet"])
            self.assertEqual(res["immediateTmSetNonBlack"], 0)
            self.assertEqual(res["pausedWfNonBlack"], 0)
            self.assertEqual(res["pausedScopeBandBNonBlack"], 0)
            self.assertGreater(res["replayWfNonBlack"], 0)
            self.assertEqual(res["replayAfterPlayTickNonBlack"], res["replayWfNonBlack"])
            self.assertTrue(res["sameCanvasAfterTmLive"])
            self.assertEqual(res["wfTsAfterTmLive"], res["expectedTsAfterTmLive"])
            self.assertEqual(res["immediateTmLiveNonBlack"], 0)
            self.assertEqual(res["after16msLiveNonBlack"], 0)
            self.assertTrue(res["nullCanvasResetOk"])
        finally:
            ctx.close()

    def test_continuous_playback_retains_hud_r_slices_and_peaks(self):
        ctx, page, errors = self._open_hud_page(deep_hists={})
        try:
            page.evaluate(
                """() => {
                    if (typeof window.pauseLiveLink === "function") window.pauseLiveLink();
                    var nowSec = Date.now() / 1000;
                    var pts2g = [];
                    var pts5g = [];
                    var ptsLte = [];
                    for (var m = 0; m <= 60; m += 2) {
                        var ts = nowSec - m * 60;
                        pts2g.push([ts, -38 - (m % 6)]);
                        pts5g.push([ts, -44 - (m % 5)]);
                        ptsLte.push([ts, -52 - (m % 4)]);
                    }
                    var histData = {
                        "w:aa:bb:cc:11:22:01": pts2g,
                        "w:aa:bb:cc:11:22:02": pts5g,
                        "c:201": ptsLte
                    };
                    window.M = {
                        state: {
                            lte_cells: [{ pci: 201, earfcn: 900, rsrp: -52, t: nowSec }]
                        },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:11:22:01", ssid: "REPLAY_2G", mhz: 2437, chan: 6, rssi: -38, first: nowSec - 3600, last: nowSec },
                            { bssid: "aa:bb:cc:11:22:02", ssid: "REPLAY_5G", mhz: 5240, chan: 48, rssi: -44, first: nowSec - 3600, last: nowSec }
                        ]
                    };
                    window.tmLive();
                    window.HISTS = histData;
                    window.TM_HISTS = histData;
                    window.TM.deep = true;
                    window.render();

                    window.__resetCount = 0;
                    window.__wfClearCount = 0;
                    window.__tmPlayTicks = [];

                    var origReset = window.resetHudScopeHistory;
                    window.resetHudScopeHistory = function() {
                        window.__resetCount++;
                        return origReset.apply(this, arguments);
                    };

                    var origWfClear = window.hudWfClear;
                    window.hudWfClear = function() {
                        window.__wfClearCount++;
                        return origWfClear.apply(this, arguments);
                    };

                    function countNonZeroSlices() {
                        var n = 0;
                        for (var r = 0; r < window.HUD_R.length; r++) {
                            var row = window.HUD_R[r];
                            var maxV = 0;
                            for (var i = 0; i < row.length; i++) {
                                if (row[i] > maxV) maxV = row[i];
                            }
                            if (maxV > 0) n++;
                        }
                        return n;
                    }

                    var origTmSet = window.tmSet;
                    window.tmSet = function(minAgo, fromPlay) {
                        var prevOn = window.TM.on;
                        var resetsBefore = window.__resetCount;
                        var wfClearsBefore = window.__wfClearCount;
                        var out = origTmSet.apply(this, arguments);
                        if (fromPlay) {
                            window.__tmPlayTicks.push({
                                minAgo: minAgo,
                                prevOn: prevOn,
                                resetsDelta: window.__resetCount - resetsBefore,
                                wfClearsDelta: window.__wfClearCount - wfClearsBefore,
                                nonZeroSlices: countNonZeroSlices(),
                                maxPk: Math.max.apply(null, window.HUD_PK)
                            });
                        }
                        return out;
                    };
                }"""
            )

            # Start continuous playback from LIVE via #tmpb
            page.locator("#tmpb").click()
            page.wait_for_function(
                "() => window.__tmPlayTicks && window.__tmPlayTicks.length >= 6",
                timeout=5000,
            )

            res = page.evaluate(
                """() => {
                    function countNonZeroSlices() {
                        var n = 0;
                        for (var r = 0; r < window.HUD_R.length; r++) {
                            var row = window.HUD_R[r];
                            var maxV = 0;
                            for (var i = 0; i < row.length; i++) {
                                if (row[i] > maxV) maxV = row[i];
                            }
                            if (maxV > 0) n++;
                        }
                        return n;
                    }
                    function countWfLitPixels() {
                        if (!window.HUD_WF) return 0;
                        var wctx = window.HUD_WF.getContext("2d");
                        var d = wctx.getImageData(0, 0, window.HUD_WF.width, window.HUD_WF.height).data;
                        var lit = 0;
                        for (var p = 0; p < d.length; p += 4) {
                            if (d[p] > 0 || d[p + 1] > 0 || d[p + 2] > 0) lit++;
                        }
                        return lit;
                    }

                    // Pause playback to snapshot steady state
                    if (window.TM.play) document.getElementById("tmpb").click();
                    var ticks = window.__tmPlayTicks.slice();
                    var finalNonZeroSlices = countNonZeroSlices();
                    var finalMaxPk = Math.max.apply(null, window.HUD_PK);
                    var resetsDuringPlay = window.__resetCount;
                    var wfClearsDuringPlay = window.__wfClearCount;

                    // Manual scrub tmSet(40) must flush HUD_R, HUD_PK, and HUD_WF immediately
                    window.tmSet(40);
                    var afterScrubResets = window.__resetCount;
                    var afterScrubSlices = countNonZeroSlices();
                    var afterScrubMaxPk = Math.max.apply(null, window.HUD_PK);
                    var afterScrubWfLit = countWfLitPixels();

                    // Populate one frame, then return to LIVE via tmLive() -> must flush again
                    window.hudScopeLoop();
                    window.tmLive();
                    var afterLiveResets = window.__resetCount;
                    var afterLiveSlices = countNonZeroSlices();
                    var afterLiveMaxPk = Math.max.apply(null, window.HUD_PK);
                    var afterLiveWfLit = countWfLitPixels();

                    return {
                        ticks: ticks,
                        totalSlices: window.HUD_SLICES,
                        finalNonZeroSlices: finalNonZeroSlices,
                        finalMaxPk: finalMaxPk,
                        resetsDuringPlay: resetsDuringPlay,
                        wfClearsDuringPlay: wfClearsDuringPlay,
                        afterScrubResets: afterScrubResets,
                        afterScrubSlices: afterScrubSlices,
                        afterScrubMaxPk: afterScrubMaxPk,
                        afterScrubWfLit: afterScrubWfLit,
                        afterLiveResets: afterLiveResets,
                        afterLiveSlices: afterLiveSlices,
                        afterLiveMaxPk: afterLiveMaxPk,
                        afterLiveWfLit: afterLiveWfLit
                    };
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            ticks = res["ticks"]
            self.assertGreaterEqual(len(ticks), 6)

            # Tick 1 transitions from LIVE -> REPLAY (prevOn === false) and resets once
            self.assertFalse(ticks[0]["prevOn"])
            self.assertEqual(ticks[0]["resetsDelta"], 1)
            self.assertEqual(ticks[0]["wfClearsDelta"], 1)

            # Subsequent continuous ticks (prevOn === true) must NOT reset HUD_R/HUD_PK or clear HUD_WF
            for idx, tick in enumerate(ticks[1:], start=2):
                self.assertTrue(tick["prevOn"], f"Tick {idx} expected prevOn=true")
                self.assertEqual(
                    tick["resetsDelta"],
                    0,
                    f"Tick {idx} unexpectedly called resetHudScopeHistory(): {tick}",
                )
                self.assertEqual(
                    tick["wfClearsDelta"],
                    0,
                    f"Tick {idx} unexpectedly called hudWfClear(): {tick}",
                )
                self.assertGreater(
                    tick["maxPk"],
                    50.0,
                    f"Tick {idx} dropped HUD_PK peak: {tick}",
                )

            self.assertEqual(res["resetsDuringPlay"], 1)
            self.assertEqual(res["wfClearsDuringPlay"], 1)
            # Across continuous playback, HUD_R reaches all 8/8 non-zero slices and retains peaks
            self.assertEqual(res["finalNonZeroSlices"], res["totalSlices"])
            self.assertEqual(res["totalSlices"], 8)
            self.assertGreater(res["finalMaxPk"], 50.0)

            # Manual scrub tmSet(40) flushes HUD_R, HUD_PK, and HUD_WF immediately
            self.assertEqual(res["afterScrubResets"], 2)
            self.assertEqual(res["afterScrubSlices"], 0)
            self.assertEqual(res["afterScrubMaxPk"], 0.0)
            self.assertEqual(res["afterScrubWfLit"], 0)

            # tmLive() flushes HUD_R, HUD_PK, and HUD_WF immediately
            self.assertEqual(res["afterLiveResets"], 3)
            self.assertEqual(res["afterLiveSlices"], 0)
            self.assertEqual(res["afterLiveMaxPk"], 0.0)
            self.assertEqual(res["afterLiveWfLit"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
