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

    def test_hud_scope_loop_strict_chrome56_es5(self):
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        for pattern, label in forbidden:
            self.assertIsNone(
                re.search(pattern, self.hud_body),
                f"ES5 violation ({label}) found in hudScopeLoop",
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

    def test_view_switches_visibility_hide_and_in_hud_stall_do_not_extrude_history(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    var origHiddenDesc = Object.getOwnPropertyDescriptor(document, "hidden");
                    var simHidden = false;
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return simHidden; }
                    });

                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.WATCH = {};
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:10", id: "LIVE_AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ];

                        // Initialize HUD_WF canvas
                        window.hudScopeLoop();
                        var wfCanvas = window.HUD_WF;
                        var wctx = wfCanvas.getContext("2d");
                        var stepMs = 10000 / wfCanvas.height;

                        function clearWf() {
                            wctx.fillStyle = "#000000";
                            wctx.fillRect(0, 0, wfCanvas.width, wfCanvas.height);
                        }

                        function countNonBlackRows(xPos) {
                            var img = wctx.getImageData(xPos, 0, 1, wfCanvas.height).data;
                            var nonBlack = [];
                            for (var y = 0; y < wfCanvas.height; y++) {
                                var off = y * 4;
                                if (img[off] > 0 || img[off + 1] > 0 || img[off + 2] > 0) {
                                    nonBlack.push(y);
                                }
                            }
                            return nonBlack;
                        }

                        function peakXFor(skey) {
                            for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                                if (window.HUD_PEAKS[i].c.skey === skey) {
                                    return Math.round(window.HUD_PEAKS[i].x);
                                }
                            }
                            return -1;
                        }

                        var apX = peakXFor("w:aa:bb:cc:dd:ee:10");

                        // 1) 11s view switch: hud -> wifi -> hud
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        window.VIEW = "wifi";
                        window.hudScopeLoop(); // exit guard resets HUD_WF_TS = 0
                        var wifiExitWfTs = window.HUD_WF_TS;
                        simNow += 11000;
                        window.lastMsg = simNow;
                        window.VIEW = "hud";
                        window.hudScopeLoop(); // frame 1 after return
                        var wifiFrame1Rows = countNonBlackRows(apX);
                        var wifiReanchoredTs = window.HUD_WF_TS;
                        simNow += Math.ceil(stepMs) + 1;
                        window.hudScopeLoop(); // next normal tick paints 1 row
                        var wifiFrame2Rows = countNonBlackRows(apX);

                        // 2) 5s view switch: hud -> ops -> hud
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        window.VIEW = "ops";
                        window.hudScopeLoop();
                        var opsExitWfTs = window.HUD_WF_TS;
                        simNow += 5000;
                        window.lastMsg = simNow;
                        window.VIEW = "hud";
                        window.hudScopeLoop(); // frame 1 after return
                        var opsFrame1Rows = countNonBlackRows(apX);

                        // 3) visibilitychange hide and wake after 11s
                        clearWf();
                        window.HUD_LAST_TS = simNow;
                        window.HUD_RIDGE_ACC = 55;
                        window.HUD_WF_TS = simNow;
                        simHidden = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        var hiddenReset = {
                            lastTs: window.HUD_LAST_TS,
                            ridgeAcc: window.HUD_RIDGE_ACC,
                            wfTs: window.HUD_WF_TS
                        };
                        simNow += 11000;
                        window.lastMsg = simNow;
                        simHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.hudScopeLoop(); // frame 1 after wake
                        var wakeFrame1Rows = countNonBlackRows(apX);

                        // 4) 11s in-HUD animation stall with a new watched emitter
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        simNow += 11000;
                        window.lastMsg = simNow;
                        window.WATCH = { "w:aa:bb:cc:dd:ee:99": 1 };
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:99", id: "STALL_LOCK", type: "WIFI BSS", mhz: 5220, sig: -42 }
                        ];
                        window.hudScopeLoop();
                        var lockPeakX = peakXFor("w:aa:bb:cc:dd:ee:99");
                        var lockWx0 = lockPeakX - 8;
                        var stallLeftRailRows = countNonBlackRows(lockWx0 + 2);
                        var stallRightRailRows = countNonBlackRows(lockWx0 + 12);
                        var stallGapRows = countNonBlackRows(lockWx0 + 7);
                        var stallLeftY0 = Array.prototype.slice.call(wctx.getImageData(lockWx0 + 2, 0, 1, 1).data);
                        var stallLeftY1 = Array.prototype.slice.call(wctx.getImageData(lockWx0 + 2, 1, 1, 1).data);

                        // 5) Short 2-tick hitch (shift = 2) leaves y=1 black and paints only y=0
                        simNow += Math.floor(stepMs * 2.2);
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var hitchLeftRailRows = countNonBlackRows(lockWx0 + 2);

                        // 6) Backward clock jump re-anchors HUD_WF_TS without throwing or scrolling
                        var tsBeforeBack = window.HUD_WF_TS;
                        simNow -= 5000;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var tsAfterBack = window.HUD_WF_TS;
                        var backJumpRows = countNonBlackRows(lockWx0 + 2);

                        return {
                            wifiExitWfTs: wifiExitWfTs,
                            wifiFrame1Rows: wifiFrame1Rows,
                            wifiReanchoredTs: wifiReanchoredTs,
                            wifiFrame2Rows: wifiFrame2Rows,
                            opsExitWfTs: opsExitWfTs,
                            opsFrame1Rows: opsFrame1Rows,
                            hiddenReset: hiddenReset,
                            wakeFrame1Rows: wakeFrame1Rows,
                            stallLeftRailRows: stallLeftRailRows,
                            stallRightRailRows: stallRightRailRows,
                            stallGapRows: stallGapRows,
                            stallLeftY0: stallLeftY0,
                            stallLeftY1: stallLeftY1,
                            hitchLeftRailRows: hitchLeftRailRows,
                            tsBeforeBack: tsBeforeBack,
                            tsAfterBack: tsAfterBack,
                            simNowFinal: simNow,
                            backJumpRows: backJumpRows
                        };
                    } finally {
                        if (origHiddenDesc) {
                            Object.defineProperty(document, "hidden", origHiddenDesc);
                        } else {
                            delete document.hidden;
                        }
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            # 1) 11s wifi switch: reset on exit, zero extruded rows on frame 1, 1 row on next tick
            self.assertEqual(res["wifiExitWfTs"], 0)
            self.assertEqual(res["wifiFrame1Rows"], [])
            self.assertGreater(res["wifiReanchoredTs"], 0)
            self.assertEqual(res["wifiFrame2Rows"], [0])

            # 2) 5s ops switch: reset on exit, zero extruded rows on frame 1
            self.assertEqual(res["opsExitWfTs"], 0)
            self.assertEqual(res["opsFrame1Rows"], [])

            # 3) visibilitychange hide/wake: accumulators reset on hide, zero extruded rows on frame 1
            self.assertEqual(res["hiddenReset"], {"lastTs": 0, "ridgeAcc": 0, "wfTs": 0})
            self.assertEqual(res["wakeFrame1Rows"], [])

            # 4) 11s in-HUD stall: magenta lock rails painted ONLY at y=0, y=1..69 pure black
            self.assertEqual(res["stallLeftRailRows"], [0])
            self.assertEqual(res["stallRightRailRows"], [0])
            self.assertEqual(res["stallGapRows"], [])
            self.assertGreater(res["stallLeftY0"][0], 140)
            self.assertLess(res["stallLeftY0"][1], 30)
            self.assertGreater(res["stallLeftY0"][2], 70)
            self.assertEqual(res["stallLeftY1"][:3], [0, 0, 0])

            # 5) 300ms hitch (shift=2): prior y=0 moved to y=2, y=1 is black silence, new live paint at y=0
            self.assertEqual(res["hitchLeftRailRows"], [0, 2])

            # 6) Backward clock jump: re-anchored to simNow without shifting rows
            self.assertEqual(res["tsAfterBack"], res["simNowFinal"])
            self.assertLess(res["tsAfterBack"], res["tsBeforeBack"])
            self.assertEqual(res["backJumpRows"], [0, 2])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
