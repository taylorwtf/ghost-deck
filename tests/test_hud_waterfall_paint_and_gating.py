"""Regression tests for HUD_WF two-pass painter order and pause/stale scroll gating."""

import functools
import re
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
from tests.test_terrain_and_boot_perf import _extract_function_body


class TestHudWaterfallStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.req_body = _extract_function_body(cls.html, "function requestHudScopeFrame()")

    def test_hud_scope_loop_strict_chrome56_es5(self):
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        for fn_name, body in (("hudScopeLoop", self.hud_body), ("requestHudScopeFrame", self.req_body)):
            for pattern, label in forbidden:
                self.assertIsNone(
                    re.search(pattern, body),
                    f"ES5 violation ({label}) found in {fn_name}",
                )

    def test_peaks_sort_order_preserved_for_callouts(self):
        self.assertIn(
            "peaks.sort(function(a,b){return b.sig-a.sig;});",
            self.hud_body,
        )

    def test_two_pass_waterfall_and_state_gating_present(self):
        self.assertIn("if(p3.hot)continue;", self.hud_body)
        self.assertIn("if(!p4.hot)continue;", self.hud_body)
        self.assertIn('wx.fillStyle="#000000";wx.fillRect(wx0,0,16,rows);', self.hud_body)
        self.assertIn("PAUSED", self.hud_body)
        self.assertIn("REPLAY", self.hud_body)
        self.assertIn("STALE", self.hud_body)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudWaterfallBrowser(unittest.TestCase):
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

    def _open_hud_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def test_two_pass_watched_and_hovered_rails_under_cochannel_crowd(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.WATCH = { "w:aa:bb:cc:dd:ee:01": 1 };
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "TARGET_AP", type: "WIFI BSS", mhz: 2437, sig: -45 },
                            { skey: "w:11:22:33:44:55:01", id: "NEIGHBOR_1", type: "WIFI BSS", mhz: 2437, sig: -88 },
                            { skey: "w:11:22:33:44:55:02", id: "NEIGHBOR_2", type: "WIFI BSS", mhz: 2437, sig: -88 },
                            { skey: "w:11:22:33:44:55:03", id: "NEIGHBOR_3", type: "WIFI BSS", mhz: 2437, sig: -88 },
                            { skey: "w:11:22:33:44:55:04", id: "NEIGHBOR_4", type: "WIFI BSS", mhz: 2437, sig: -88 },
                            { skey: "w:11:22:33:44:55:05", id: "NEIGHBOR_5", type: "WIFI BSS", mhz: 2437, sig: -88 }
                        ];

                        // Initialize HUD_WF and step 2 rows
                        window.hudScopeLoop();
                        window.HUD_WF_TS = simNow;
                        simNow += 300;
                        window.hudScopeLoop();

                        var targetPeak = null;
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:01") {
                                targetPeak = window.HUD_PEAKS[i];
                                break;
                            }
                        }
                        var wx0 = Math.round(targetPeak.x - 8);
                        var wctx = window.HUD_WF.getContext("2d");
                        function pxAt(xPos, yPos) {
                            var d = wctx.getImageData(xPos, yPos, 1, 1).data;
                            return [d[0], d[1], d[2], d[3]];
                        }
                        var leftRail = pxAt(wx0 + 2, 0);
                        var centerGap = [];
                        for (var gx = 0; gx < 4; gx++) {
                            centerGap.push(pxAt(wx0 + 6 + gx, 0));
                        }
                        var rightRail = pxAt(wx0 + 12, 0);

                        // Also test HUD_HOVER promoting an unwatched target to hot double-rail
                        window.WATCH = {};
                        window.HUD_HOVER = "w:aa:bb:cc:dd:ee:01";
                        simNow += 200;
                        window.hudScopeLoop();
                        var hoverLeft = pxAt(wx0 + 2, 0);
                        var hoverGap = pxAt(wx0 + 7, 0);
                        var hoverRight = pxAt(wx0 + 12, 0);

                        return {
                            bn: targetPeak.bn,
                            wx0: wx0,
                            leftRail: leftRail,
                            centerGap: centerGap,
                            rightRail: rightRail,
                            hoverLeft: hoverLeft,
                            hoverGap: hoverGap,
                            hoverRight: hoverRight,
                            canvasDims: [
                                document.getElementById("hudScopeC").width,
                                document.getElementById("hudScopeC").height,
                                window.HUD_WF.width,
                                window.HUD_WF.height
                            ],
                            plotDims: [
                                window.HUD_SCOPE_PLOT.W,
                                window.HUD_SCOPE_PLOT.H,
                                window.HUD_SCOPE_PLOT.W,
                                window.HUD_SCOPE_PLOT.H - window.HUD_SCOPE_PLOT.SH - 2
                            ]
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["canvasDims"], res["plotDims"])
            self.assertGreaterEqual(res["plotDims"][1], 220)
            self.assertEqual(res["bn"], 48)

            for side, rgb in (("leftRail", res["leftRail"]), ("rightRail", res["rightRail"])):
                self.assertGreater(rgb[0], 140, f"{side} R expected >140, got {rgb}")
                self.assertLess(rgb[1], 30, f"{side} G expected <30, got {rgb}")
                self.assertGreater(rgb[2], 70, f"{side} B expected >70, got {rgb}")

            for idx, rgb in enumerate(res["centerGap"]):
                self.assertEqual(
                    rgb[:3],
                    [0, 0, 0],
                    f"center gap pixel {idx} expected RGB(0,0,0), got {rgb}",
                )

            # Hover promotion should produce the same crisp magenta rails + black gap
            self.assertGreater(res["hoverLeft"][0], 140)
            self.assertLess(res["hoverLeft"][1], 30)
            self.assertGreater(res["hoverLeft"][2], 70)
            self.assertEqual(res["hoverGap"][:3], [0, 0, 0])
            self.assertGreater(res["hoverRight"][0], 140)
            self.assertLess(res["hoverRight"][1], 30)
            self.assertGreater(res["hoverRight"][2], 70)
        finally:
            ctx.close()

    def test_pause_stale_cached_replay_and_resume_scroll_gating(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };

                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var wfCanvas = window.HUD_WF;
                        var scopeCanvas = document.getElementById("hudScopeC");

                        function runWindow(setupFn, durationMs, frameStepMs) {
                            var shiftedRows = 0;
                            var lastGutterTexts = [];
                            setupFn(simNow);
                            window.HUD_WF_TS = simNow;

                            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                                if (this.canvas === wfCanvas && x === 0 && y === 0 && w === wfCanvas.width && this.fillStyle === "#000000") {
                                    shiftedRows += h;
                                }
                                return origFillRect.apply(this, arguments);
                            };
                            CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                                if (this.canvas === scopeCanvas && x === 10 && y > window.HUD_SCOPE_PLOT.SH) {
                                    lastGutterTexts.push(String(txt));
                                }
                                return origFillText.apply(this, arguments);
                            };

                            try {
                                var steps = Math.round(durationMs / frameStepMs);
                                for (var s = 1; s <= steps; s++) {
                                    lastGutterTexts = [];
                                    simNow += frameStepMs;
                                    window.hudScopeLoop();
                                }
                            } finally {
                                CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                                CanvasRenderingContext2D.prototype.fillText = origFillText;
                            }
                            return { rows: shiftedRows, gutter: lastGutterTexts };
                        }

                        var pausedRes = runWindow(function(t) {
                            window.TM.on = true;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = t;
                        }, 1600, 50);

                        var cachedRes = runWindow(function(t) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = true;
                            window.lastMsg = t;
                        }, 1600, 50);

                        var disconnectedRes = runWindow(function() {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = 0;
                        }, 1600, 50);

                        var stale20sRes = runWindow(function(t) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = t - 21000;
                        }, 1600, 50);

                        var replayRes = runWindow(function(t) {
                            window.TM.on = true;
                            window.TM.play = true;
                            window.IS_CACHED = false;
                            window.lastMsg = t;
                        }, 1600, 50);

                        // Freeze for 1600ms, then resume live telemetry without resetting HUD_WF_TS manually
                        window.TM.on = true;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        for (var f = 0; f < 32; f++) {
                            simNow += 50;
                            window.hudScopeLoop();
                        }

                        // Now resume live telemetry
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;

                        var resumeStep1Rows = 0;
                        var resumeStep2Rows = 0;
                        var resumeGutter = [];
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas === wfCanvas && x === 0 && y === 0 && w === wfCanvas.width && this.fillStyle === "#000000") {
                                resumeStep1Rows += h;
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                            if (this.canvas === scopeCanvas && x === 10 && y > window.HUD_SCOPE_PLOT.SH) {
                                resumeGutter.push(String(txt));
                            }
                            return origFillText.apply(this, arguments);
                        };
                        // Immediate frame after resume (16ms): should NOT burst-scroll
                        simNow += 16;
                        window.hudScopeLoop();
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.fillText = origFillText;

                        // Next stepMs tick (10000 / WH): should shift exactly 1 row
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas === wfCanvas && x === 0 && y === 0 && w === wfCanvas.width && this.fillStyle === "#000000") {
                                resumeStep2Rows += h;
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        simNow += Math.ceil(10000 / wfCanvas.height);
                        window.hudScopeLoop();
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;

                        return {
                            paused: pausedRes,
                            cached: cachedRes,
                            disconnected: disconnectedRes,
                            stale20s: stale20sRes,
                            replay: replayRes,
                            resumeImmediateRows: resumeStep1Rows,
                            resumeNextTickRows: resumeStep2Rows,
                            resumeGutter: resumeGutter
                        };
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.fillText = origFillText;
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            self.assertEqual(res["paused"]["rows"], 0)
            self.assertEqual(res["paused"]["gutter"], ["WF", "PAUSED"])

            self.assertEqual(res["cached"]["rows"], 0)
            self.assertEqual(res["cached"]["gutter"], ["WF", "STALE"])

            self.assertEqual(res["disconnected"]["rows"], 0)
            self.assertEqual(res["disconnected"]["gutter"], ["WF", "STALE"])

            self.assertEqual(res["stale20s"]["rows"], 0)
            self.assertEqual(res["stale20s"]["gutter"], ["WF", "STALE"])

            self.assertGreater(res["replay"]["rows"], 0)
            self.assertEqual(res["replay"]["gutter"], ["WF", "REPLAY"])

            self.assertEqual(res["resumeImmediateRows"], 0)
            self.assertEqual(res["resumeNextTickRows"], 1)
            self.assertEqual(res["resumeGutter"], ["WF", "10s"])
        finally:
            ctx.close()

    def test_frozen_states_zero_upper_scope_motion_and_idle_raf(self):
        ctx, page, errors = self._open_hud_page()
        try:
            page.evaluate("window.poll = function() {}; window.connect = function() {};")
            states = ["paused", "stale", "disconnected", "cached"]
            for state in states:
                page.evaluate(
                    """(state) => {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = Date.now();
                        window.HUD_HOVER = null;
                        window.WATCH = {};
                        window.updateHudScope([
                            { skey: "w:aa:bb:cc:dd:01", id: "AP_ALPHA", type: "WIFI BSS", mhz: 2437, sig: -48 },
                            { skey: "w:aa:bb:cc:dd:02", id: "AP_BETA", type: "WIFI BSS", mhz: 5180, sig: -62 }
                        ]);
                        // Run a few live frames to seed HUD_R, HUD_PK, and HUD_SWEEP_U
                        var t0 = Date.now();
                        window.HUD_LAST_TS = t0 - 80;
                        window.HUD_SWEEP_U = 0.25;
                        window.hudScopeLoop();
                        window.HUD_LAST_TS = t0 - 80;
                        window.hudScopeLoop();

                        if (state === "paused") {
                            window.TM.on = true;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = Date.now();
                        } else if (state === "stale") {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = Date.now() - 25000;
                        } else if (state === "disconnected") {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = 0;
                        } else if (state === "cached") {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = true;
                            window.lastMsg = Date.now();
                        }
                        window.requestHudScopeFrame();
                    }""",
                    state,
                )
                page.wait_for_timeout(100)

                page.evaluate(
                    """() => {
                        var sc = document.getElementById("hudScopeC");
                        var ctx2d = sc.getContext("2d");
                        var sh = window.HUD_SCOPE_PLOT.SH;
                        var img = ctx2d.getImageData(0, 0, sc.width, sh).data;
                        var rSnap = [];
                        for (var i = 0; i < window.HUD_R.length; i++) {
                            rSnap.push(Array.prototype.slice.call(window.HUD_R[i]));
                        }
                        window.__freezeSnap = {
                            img: new Uint8ClampedArray(img),
                            hudR: rSnap,
                            hudPk: Array.prototype.slice.call(window.HUD_PK),
                            sweepU: window.HUD_SWEEP_U,
                            frm: window.HUD_FRM,
                            rafBefore: window.HUD_RAF
                        };
                    }"""
                )

                page.wait_for_timeout(550)

                diff = page.evaluate(
                    """() => {
                        var snap = window.__freezeSnap;
                        var sc = document.getElementById("hudScopeC");
                        var ctx2d = sc.getContext("2d");
                        var sh = window.HUD_SCOPE_PLOT.SH;
                        var curImg = ctx2d.getImageData(0, 0, sc.width, sh).data;
                        var changedPixels = 0;
                        for (var p = 0; p < curImg.length; p += 4) {
                            if (
                                curImg[p] !== snap.img[p] ||
                                curImg[p + 1] !== snap.img[p + 1] ||
                                curImg[p + 2] !== snap.img[p + 2] ||
                                curImg[p + 3] !== snap.img[p + 3]
                            ) {
                                changedPixels++;
                            }
                        }
                        var hudRChanged = (window.HUD_R.length !== snap.hudR.length);
                        if (!hudRChanged) {
                            for (var ri = 0; ri < window.HUD_R.length; ri++) {
                                for (var bi = 0; bi < window.HUD_BINS; bi++) {
                                    if (window.HUD_R[ri][bi] !== snap.hudR[ri][bi]) {
                                        hudRChanged = true;
                                        break;
                                    }
                                }
                                if (hudRChanged) break;
                            }
                        }
                        var hudPkChanged = false;
                        for (var pk = 0; pk < window.HUD_BINS; pk++) {
                            if (window.HUD_PK[pk] !== snap.hudPk[pk]) {
                                hudPkChanged = true;
                                break;
                            }
                        }
                        return {
                            changedPixels: changedPixels,
                            hudRChanged: hudRChanged,
                            hudPkChanged: hudPkChanged,
                            sweepChanged: window.HUD_SWEEP_U !== snap.sweepU,
                            frmDelta: window.HUD_FRM - snap.frm,
                            rafBefore: snap.rafBefore,
                            rafAfter: window.HUD_RAF
                        };
                    }"""
                )

                self.assertEqual(errors, [], f"Unexpected browser errors in {state}: {errors}")
                self.assertEqual(diff["rafBefore"], 0, f"{state}: expected HUD_RAF===0 before wait")
                self.assertEqual(diff["rafAfter"], 0, f"{state}: expected HUD_RAF===0 after wait")
                self.assertEqual(diff["frmDelta"], 0, f"{state}: expected 0 rAF frames while frozen")
                self.assertEqual(diff["changedPixels"], 0, f"{state}: expected 0 upper-scope pixel changes")
                self.assertFalse(diff["hudRChanged"], f"{state}: expected HUD_R unchanged")
                self.assertFalse(diff["hudPkChanged"], f"{state}: expected HUD_PK unchanged")
                self.assertFalse(diff["sweepChanged"], f"{state}: expected HUD_SWEEP_U unchanged")
        finally:
            ctx.close()

    def test_frozen_hover_watch_and_paused_scrub_redraw_without_drift(self):
        ctx, page, errors = self._open_hud_page()
        try:
            page.locator("#enterB").click()
            page.wait_for_timeout(450)
            # Disable background polling timers/fetches so seeded state is not overwritten mid-test
            page.evaluate(
                """() => {
                    window.poll = function() {};
                    window.connect = function() {};
                    window.fm = function() {};
                    window.fetchEST = function() {};
                    var maxId = window.setTimeout(function() {}, 0);
                    for (var i = 1; i <= maxId; i++) {
                        window.clearTimeout(i);
                        window.clearInterval(i);
                    }
                }"""
            )
            # Seed live M, HISTS, and distinct HUD_R[0..7] slices, then pause
            setup = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    window.VIEW = "hud";
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.TM.on = false;
                    window.TM.play = false;
                    window.WATCH = {};
                    window.HUD_HOVER = null;
                    window.M = {
                        state: "OK",
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:dd:ee:01", ssid: "ALPHA_AP", mhz: 2437, chan: 6, rssi: -45, first: nowSec - 1200, last: nowSec },
                            { bssid: "aa:bb:cc:dd:ee:02", ssid: "BETA_AP", mhz: 5180, chan: 36, rssi: -68, first: nowSec - 1200, last: nowSec }
                        ],
                        ring: []
                    };
                    window.HISTS = {
                        "w:aa:bb:cc:dd:ee:01": [[nowSec - 600, -82], [nowSec, -45]],
                        "w:aa:bb:cc:dd:ee:02": [[nowSec - 600, -32], [nowSec, -68]]
                    };
                    window.TM_HISTS = window.HISTS;
                    window.TM.deep = true;
                    window.render();

                    // Populate distinct ridge slices 0..7 and known sweep position
                    for (var s = 0; s < window.HUD_SLICES; s++) {
                        for (var b = 0; b < window.HUD_BINS; b++) {
                            window.HUD_R[s][b] = 5 + s * 3 + (b % 4);
                        }
                    }
                    window.HUD_SWEEP_U = 0.31;

                    // Pause Time Machine and settle
                    window.TM.on = true;
                    window.TM.play = false;
                    window.TM.t = nowSec;
                    window.HUD_DRAWN_CONS_REV = window.HUD_CONS_REV;
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var rect = sc.getBoundingClientRect();
                    var alphaPeak = null;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:01") {
                            alphaPeak = window.HUD_PEAKS[i];
                            break;
                        }
                    }
                    var backSlices = [];
                    for (var r = 1; r < window.HUD_SLICES; r++) {
                        backSlices.push(Array.prototype.slice.call(window.HUD_R[r]));
                    }
                    var sh = window.HUD_SCOPE_PLOT.SH;
                    window.__baseImg = new Uint8ClampedArray(sc.getContext("2d").getImageData(0, 0, sc.width, sh).data);
                    window.__backSlices = backSlices;
                    return {
                        raf: window.HUD_RAF,
                        clientX: rect.left + (alphaPeak.x / sc.width) * rect.width,
                        clientY: rect.top + (120 / sc.height) * rect.height,
                        alphaBn: alphaPeak.bn
                    };
                }"""
            )
            self.assertEqual(setup["raf"], 0)

            # 1. Hover over ALPHA_AP on the scope canvas while frozen
            page.mouse.move(setup["clientX"], setup["clientY"])
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            hover_res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sh = window.HUD_SCOPE_PLOT.SH;
                    var cur = sc.getContext("2d").getImageData(0, 0, sc.width, sh).data;
                    var changed = 0;
                    for (var p = 0; p < cur.length; p += 4) {
                        if (cur[p] !== window.__baseImg[p] || cur[p+1] !== window.__baseImg[p+1] || cur[p+2] !== window.__baseImg[p+2]) changed++;
                    }
                    var backChanged = false;
                    for (var r = 1; r < window.HUD_SLICES; r++) {
                        for (var b = 0; b < window.HUD_BINS; b++) {
                            if (window.HUD_R[r][b] !== window.__backSlices[r - 1][b]) { backChanged = true; break; }
                        }
                    }
                    return {
                        hover: window.HUD_HOVER,
                        changedPixels: changed,
                        backChanged: backChanged,
                        sweepU: window.HUD_SWEEP_U,
                        raf: window.HUD_RAF
                    };
                }"""
            )
            self.assertEqual(hover_res["hover"], "w:aa:bb:cc:dd:ee:01")
            self.assertGreater(hover_res["changedPixels"], 0)
            self.assertFalse(hover_res["backChanged"])
            self.assertAlmostEqual(hover_res["sweepU"], 0.31, places=6)
            self.assertEqual(hover_res["raf"], 0)

            # Clear hover via mouseleave on scope canvas
            page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    sc.onmouseleave();
                }"""
            )
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            leave_res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sh = window.HUD_SCOPE_PLOT.SH;
                    var cur = sc.getContext("2d").getImageData(0, 0, sc.width, sh).data;
                    var changed = 0;
                    for (var p = 0; p < cur.length; p += 4) {
                        if (cur[p] !== window.__baseImg[p] || cur[p+1] !== window.__baseImg[p+1] || cur[p+2] !== window.__baseImg[p+2]) changed++;
                    }
                    return { hover: window.HUD_HOVER, diffFromBase: changed, raf: window.HUD_RAF };
                }"""
            )
            self.assertIsNone(leave_res["hover"])
            self.assertEqual(leave_res["diffFromBase"], 0)
            self.assertEqual(leave_res["raf"], 0)

            # 2. WATCH lock toggle while frozen
            page.evaluate(
                """() => {
                    window.WATCH = { "w:aa:bb:cc:dd:ee:01": 1 };
                    window.render();
                }"""
            )
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            watch_res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sh = window.HUD_SCOPE_PLOT.SH;
                    var cur = sc.getContext("2d").getImageData(0, 0, sc.width, sh).data;
                    var changed = 0;
                    for (var p = 0; p < cur.length; p += 4) {
                        if (cur[p] !== window.__baseImg[p] || cur[p+1] !== window.__baseImg[p+1] || cur[p+2] !== window.__baseImg[p+2]) changed++;
                    }
                    var alphaHot = false;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:01") alphaHot = window.HUD_PEAKS[i].hot;
                    }
                    var backChanged = false;
                    for (var r = 1; r < window.HUD_SLICES; r++) {
                        for (var b = 0; b < window.HUD_BINS; b++) {
                            if (window.HUD_R[r][b] !== window.__backSlices[r - 1][b]) { backChanged = true; break; }
                        }
                    }
                    return {
                        alphaHot: alphaHot,
                        changedPixels: changed,
                        backChanged: backChanged,
                        sweepU: window.HUD_SWEEP_U,
                        raf: window.HUD_RAF
                    };
                }"""
            )
            self.assertTrue(watch_res["alphaHot"])
            self.assertGreater(watch_res["changedPixels"], 0)
            self.assertFalse(watch_res["backChanged"])
            self.assertAlmostEqual(watch_res["sweepU"], 0.31, places=6)
            self.assertEqual(watch_res["raf"], 0)

            # 3. Paused Time Machine scrub via tmSet(10) flushes stale back ridges via resetHudScopeHistory()
            #    and updates HUD_R[0] and HUD_PK in place without advancing HUD_SWEEP_U or waking continuous rAF
            page.evaluate("window.tmSet(10);")
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            scrub_res = page.evaluate(
                """() => {
                    var backMax = 0;
                    for (var r = 1; r < window.HUD_SLICES; r++) {
                        for (var b = 0; b < window.HUD_BINS; b++) {
                            if (window.HUD_R[r][b] > backMax) backMax = window.HUD_R[r][b];
                        }
                    }
                    var betaPeak = null;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:02") betaPeak = window.HUD_PEAKS[i];
                    }
                    var betaBn = betaPeak ? betaPeak.bn : -1;
                    return {
                        backMax: backMax,
                        sweepU: window.HUD_SWEEP_U,
                        raf: window.HUD_RAF,
                        betaSig: betaPeak ? betaPeak.sig : null,
                        r0AtBeta: betaBn >= 0 ? window.HUD_R[0][betaBn] : null,
                        pkAtBeta: betaBn >= 0 ? window.HUD_PK[betaBn] : null
                    };
                }"""
            )
            self.assertEqual(scrub_res["backMax"], 0.0)
            self.assertAlmostEqual(scrub_res["sweepU"], 0.31, places=6)
            self.assertEqual(scrub_res["raf"], 0)
            self.assertEqual(scrub_res["betaSig"], -32)
            self.assertAlmostEqual(scrub_res["r0AtBeta"], 78.0, places=2)
            self.assertAlmostEqual(scrub_res["pkAtBeta"], 78.0, places=2)

            # 4. Play/Pause button wakes rAF on PLAY and re-idles on PAUSE
            page.locator("#tmpb").click()
            page.wait_for_timeout(150)
            play_res = page.evaluate("({ raf: window.HUD_RAF, sweepU: window.HUD_SWEEP_U, play: window.TM.play })")
            self.assertTrue(play_res["play"])
            self.assertNotEqual(play_res["raf"], 0)
            self.assertGreater(play_res["sweepU"], 0.31)
            self.assertLess(play_res["sweepU"], 0.45)

            page.locator("#tmpb").click()
            page.wait_for_timeout(100)
            pause_again = page.evaluate("({ raf: window.HUD_RAF, play: window.TM.play })")
            self.assertFalse(pause_again["play"])
            self.assertEqual(pause_again["raf"], 0)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
