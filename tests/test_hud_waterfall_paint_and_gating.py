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

    def test_resume_after_view_switch_hidden_reconnect_and_frame_stall(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origHiddenDesc = Object.getOwnPropertyDescriptor(Document.prototype, "hidden")
                        || Object.getOwnPropertyDescriptor(document, "hidden");
                    var simNow = 1766000000000;
                    var simHidden = false;
                    Date.now = function() { return simNow; };
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return simHidden; }
                    });

                    try {
                        var tSec = simNow / 1000;
                        window.M = {
                            state: {},
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:dd:ee:01", ssid: "RESUME_AP", mhz: 2437, chan: 6, rssi: -45, first: tSec - 60, last: tSec }
                            ],
                            lte: []
                        };
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.setView("hud");
                        window.render();
                        window.hudScopeLoop();

                        var wfCanvas = window.HUD_WF;
                        var wctx = wfCanvas.getContext("2d");
                        var WH = wfCanvas.height;
                        var stepTickMs = Math.ceil(10000 / WH);

                        var targetPeak = null;
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:01") {
                                targetPeak = window.HUD_PEAKS[i];
                                break;
                            }
                        }
                        var sampleX = Math.round(targetPeak.x);

                        function clearWf() {
                            wctx.fillStyle = "#000000";
                            wctx.fillRect(0, 0, wfCanvas.width, WH);
                        }
                        function countLitRows(fromY, toY) {
                            var n = 0;
                            for (var y = fromY; y < toY; y++) {
                                var d = wctx.getImageData(sampleX, y, 1, 1).data;
                                if (d[0] > 10 || d[1] > 10 || d[2] > 10) n++;
                            }
                            return n;
                        }

                        // 1. 12s "hud" -> "wifi" -> "hud" view switch
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        window.setView("wifi");
                        var tsAfterLeaveView = window.HUD_WF_TS;
                        simNow += 12000;
                        window.lastMsg = simNow;
                        window.setView("hud");
                        window.hudScopeLoop();
                        var viewSwitchResumeLit = countLitRows(0, WH);
                        var tsAfterViewResume = window.HUD_WF_TS;
                        simNow += stepTickMs;
                        window.hudScopeLoop();
                        var viewSwitchNextTickLit = countLitRows(0, WH);

                        // 2. 8s document.hidden hide (without running an exit hudScopeLoop frame)
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        simHidden = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        var tsAfterHide8s = window.HUD_WF_TS;
                        simNow += 8000;
                        simHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.hudScopeLoop();
                        var hide8sResumeLit = countLitRows(0, WH);
                        simNow += stepTickMs;
                        window.hudScopeLoop();
                        var hide8sNextTickLit = countLitRows(0, WH);

                        // 3. 30s hide with WebSocket lastMsg refresh on wake
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        simHidden = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        var tsAfterHide30s = window.HUD_WF_TS;
                        simNow += 30000;
                        simHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var hide30sResumeLit = countLitRows(0, WH);
                        simNow += stepTickMs;
                        window.hudScopeLoop();
                        var hide30sNextTickLit = countLitRows(0, WH);

                        // 4. Multi-second frame stall (>1000ms while HUD stays active)
                        clearWf();
                        window.HUD_WF_TS = simNow;
                        simNow += stepTickMs;
                        window.hudScopeLoop();
                        var preStallTopLit = countLitRows(0, 1);
                        var stallMs = 3000;
                        var expectedGapRows = Math.min(WH, Math.floor(stallMs / (10000 / WH)));
                        simNow += stallMs;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var stallGapLit = countLitRows(0, expectedGapRows);
                        var stallShiftedSeedLit = countLitRows(expectedGapRows, expectedGapRows + 1);
                        var tsAfterStall = window.HUD_WF_TS;
                        var simNowAtStall = simNow;
                        simNow += stepTickMs;
                        window.hudScopeLoop();
                        var stallNextTickTopLit = countLitRows(0, 1);
                        var stallNextTickGapLit = countLitRows(1, expectedGapRows + 1);

                        return {
                            tsAfterLeaveView: tsAfterLeaveView,
                            tsAfterViewResume: tsAfterViewResume,
                            viewSwitchResumeLit: viewSwitchResumeLit,
                            viewSwitchNextTickLit: viewSwitchNextTickLit,
                            tsAfterHide8s: tsAfterHide8s,
                            hide8sResumeLit: hide8sResumeLit,
                            hide8sNextTickLit: hide8sNextTickLit,
                            tsAfterHide30s: tsAfterHide30s,
                            hide30sResumeLit: hide30sResumeLit,
                            hide30sNextTickLit: hide30sNextTickLit,
                            preStallTopLit: preStallTopLit,
                            expectedGapRows: expectedGapRows,
                            stallGapLit: stallGapLit,
                            stallShiftedSeedLit: stallShiftedSeedLit,
                            tsAfterStallMatchesNow: tsAfterStall === simNowAtStall,
                            stallNextTickTopLit: stallNextTickTopLit,
                            stallNextTickGapLit: stallNextTickGapLit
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

            # 1. 12s view switch
            self.assertEqual(res["tsAfterLeaveView"], 0)
            self.assertGreater(res["tsAfterViewResume"], 0)
            self.assertEqual(res["viewSwitchResumeLit"], 0)
            self.assertEqual(res["viewSwitchNextTickLit"], 1)

            # 2. 8s document.hidden hide
            self.assertEqual(res["tsAfterHide8s"], 0)
            self.assertEqual(res["hide8sResumeLit"], 0)
            self.assertEqual(res["hide8sNextTickLit"], 1)

            # 3. 30s hide with WebSocket lastMsg refresh
            self.assertEqual(res["tsAfterHide30s"], 0)
            self.assertEqual(res["hide30sResumeLit"], 0)
            self.assertEqual(res["hide30sNextTickLit"], 1)

            # 4. Multi-second frame stall (>1000ms)
            self.assertEqual(res["preStallTopLit"], 1)
            self.assertGreater(res["expectedGapRows"], 10)
            self.assertEqual(res["stallGapLit"], 0)
            self.assertEqual(res["stallShiftedSeedLit"], 1)
            self.assertTrue(res["tsAfterStallMatchesNow"])
            self.assertEqual(res["stallNextTickTopLit"], 1)
            self.assertEqual(res["stallNextTickGapLit"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
