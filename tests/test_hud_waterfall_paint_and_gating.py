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
        cls.wf_clear_body = _extract_function_body(cls.html, "function hudWfClear()")
        cls.tm_set_body = _extract_function_body(cls.html, "function tmSet(minAgo,fromPlay)")
        cls.tm_live_body = _extract_function_body(cls.html, "function tmLive()")

    def test_hud_scope_loop_strict_chrome56_es5(self):
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        targets = (
            ("hudScopeLoop", self.hud_body),
            ("hudWfClear", self.wf_clear_body),
            ("tmSet", self.tm_set_body),
            ("tmLive", self.tm_live_body),
        )
        for fn_name, body in targets:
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
        self.assertIn("if(p3.watched)continue;", self.hud_body)
        self.assertIn("if(!p4.watched)continue;", self.hud_body)
        self.assertNotIn('wx.fillRect(wx0,0,16,rows);', self.hud_body)
        self.assertIn("SPEC_PROJ.bandForBin", self.hud_body)
        self.assertIn("HUD_WF._dpr=dpr", self.hud_body)
        self.assertIn("x.drawImage(HUD_WF,0,0,HUD_WF.width,HUD_WF.height,0,SH+2,W,WH);", self.hud_body)
        self.assertIn("if(wx0.setTransform)wx0.setTransform(1,0,0,1,0,0);", self.wf_clear_body)
        self.assertIn("PAUSED", self.hud_body)
        self.assertIn("REPLAY", self.hud_body)
        self.assertIn("STALE", self.hud_body)
        self.assertIn('typeof hudWfClear==="function"', self.tm_set_body)
        self.assertIn('typeof hudWfClear==="function"', self.tm_live_body)

    def test_sleep_mode_waterfall_dirty_gating_present(self):
        update_body = _extract_function_body(self.html, "function updateHudScope(cons)")
        self.assertIn("var HUD_WF_DIRTY=false;", self.html)
        self.assertIn("var HUD_WF_SEED=false;", self.html)
        self.assertIn("HUD_WF_DIRTY=true;", update_body)
        self.assertIn("HUD_WF_DIRTY=false;", self.wf_clear_body)
        self.assertIn("HUD_WF_SEED=true;", self.wf_clear_body)
        self.assertIn("function paintWfSlice(paintH)", self.hud_body)
        self.assertIn("isSleep&&!wfDirty&&!wfSeed", self.hud_body)
        self.assertIn("wfPaused&&wfSeed&&peaks.length>0", self.hud_body)
        self.assertIn("else if(isSleep&&wfSeed)", self.hud_body)
        self.assertIn("var wfMaxGapMs=isSleep?5000:1000;", self.hud_body)
        self.assertIn("if(elapsed>wfMaxGapMs)", self.hud_body)
        for pattern, label in (
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ):
            self.assertIsNone(
                re.search(pattern, update_body),
                f"ES5 violation ({label}) found in updateHudScope",
            )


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

    def _open_hud_page(self, viewport=None, dpr=1):
        ctx = self.browser.new_context(
            viewport=viewport or {"width": 1280, "height": 800},
            device_scale_factor=dpr,
        )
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
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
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
                        var pW = window.HUD_SCOPE_PLOT.pR - window.HUD_SCOPE_PLOT.pL;
                        var binW = pW / (window.HUD_BINS - 1);
                        var watchW = Math.max(4, Math.min(16, Math.round(binW)));
                        var gW = Math.max(1, Math.min(4, Math.floor(watchW * 0.25)));
                        var rW = Math.max(1, Math.floor((watchW - gW) / 2));
                        var gapSpan = watchW - rW * 2;
                        var wx0 = Math.round(targetPeak.x - watchW * 0.5);
                        var wfDpr = (typeof window.HUD_WF._dpr === "number" && window.HUD_WF._dpr > 0) ? window.HUD_WF._dpr : 1;
                        var wctx = window.HUD_WF.getContext("2d");
                        function pxAt(xPos, yPos) {
                            var d = wctx.getImageData(Math.round(xPos * wfDpr), Math.round(yPos * wfDpr), 1, 1).data;
                            return [d[0], d[1], d[2], d[3]];
                        }
                        var leftRail = pxAt(wx0 + Math.floor(rW / 2), 0);
                        var centerGap = [];
                        for (var gx = 0; gx < gapSpan; gx++) {
                            centerGap.push(pxAt(wx0 + rW + gx, 0));
                        }
                        var rightRail = pxAt(wx0 + watchW - Math.ceil(rW / 2), 0);

                        // Hovering an unwatched target must NOT paint magenta rails or erase blocks into HUD_WF
                        window.WATCH = {};
                        window.hudWfClear();
                        window.HUD_HOVER = "w:aa:bb:cc:dd:ee:01";
                        var wfLogH = window.HUD_WF._logH || window.HUD_WF.height;
                        var wfStepMs = Math.ceil(10000 / wfLogH);
                        for (var hs = 0; hs < 4; hs++) {
                            simNow += wfStepMs;
                            window.hudScopeLoop();
                        }

                        var stripW = Math.max(1, Math.round(watchW * wfDpr));
                        var stripH = Math.max(1, Math.round(4 * wfDpr));
                        var hoverWfStrip = wctx.getImageData(Math.round(wx0 * wfDpr), 0, stripW, stripH).data;
                        var hoverMagentaPx = 0;
                        var hoverCenterErased = 0;
                        var hoverCyanCenterPx = 0;
                        var centerCol = Math.floor(stripW / 2);
                        for (var hy = 0; hy < stripH; hy++) {
                            for (var hx = 0; hx < stripW; hx++) {
                                var off = (hy * stripW + hx) * 4;
                                var r0 = hoverWfStrip[off], g0 = hoverWfStrip[off + 1], b0 = hoverWfStrip[off + 2];
                                if (r0 > 120 && g0 < 60 && b0 > 60) hoverMagentaPx++;
                            }
                            var cOff = (hy * stripW + centerCol) * 4;
                            var cr = hoverWfStrip[cOff], cg = hoverWfStrip[cOff + 1], cb = hoverWfStrip[cOff + 2];
                            if (cr === 0 && cg === 0 && cb === 0) hoverCenterErased++;
                            if (cg > 60 && cb > 60 && cr < 80) hoverCyanCenterPx++;
                        }

                        // Verify transient hover guide is rendered on main canvas only and clears on mouseleave
                        var scopeC = document.getElementById("hudScopeC");
                        var sctx = scopeC.getContext("2d");
                        var sdpr = (typeof scopeC._dpr === "number" && scopeC._dpr > 0) ? scopeC._dpr : 1;
                        var hoverProbeX = Math.round(targetPeak.x * sdpr);
                        var hoverProbeY = Math.round((window.HUD_SCOPE_PLOT.SH + 2 + Math.floor(wfLogH / 2)) * sdpr);
                        var mainHoverPx = sctx.getImageData(hoverProbeX, hoverProbeY, 1, 1).data;
                        window.HUD_HOVER = null;
                        window.hudScopeLoop();
                        var mainAfterLeavePx = sctx.getImageData(hoverProbeX, hoverProbeY, 1, 1).data;

                        return {
                            bn: targetPeak.bn,
                            wx0: wx0,
                            watchW: watchW,
                            leftRail: leftRail,
                            centerGap: centerGap,
                            rightRail: rightRail,
                            hoverMagentaPx: hoverMagentaPx,
                            hoverCenterErased: hoverCenterErased,
                            hoverCyanCenterPx: hoverCyanCenterPx,
                            mainHoverPx: [mainHoverPx[0], mainHoverPx[1], mainHoverPx[2]],
                            mainAfterLeavePx: [mainAfterLeavePx[0], mainAfterLeavePx[1], mainAfterLeavePx[2]],
                            canvasDims: [
                                scopeC.width,
                                scopeC.height,
                                window.HUD_WF.width,
                                window.HUD_WF.height
                            ],
                            plotDims: [
                                Math.round(window.HUD_SCOPE_PLOT.W * sdpr),
                                Math.round(window.HUD_SCOPE_PLOT.H * sdpr),
                                Math.round(window.HUD_SCOPE_PLOT.W * sdpr),
                                Math.round((window.HUD_SCOPE_PLOT.H - window.HUD_SCOPE_PLOT.SH - 2) * sdpr)
                            ]
                        };
                    } finally {
                        performance.now = origPerfNow;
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

            # Hovering an unwatched target must leave HUD_WF purely cyan with zero magenta or erase blocks
            self.assertEqual(res["hoverMagentaPx"], 0)
            self.assertEqual(res["hoverCenterErased"], 0)
            self.assertGreater(res["hoverCyanCenterPx"], 0)
            # Transient hover guide appears on main canvas and vanishes cleanly on mouseleave
            self.assertGreater(res["mainHoverPx"][0], 20)
            self.assertEqual(res["mainAfterLeavePx"], [0, 0, 0])
        finally:
            ctx.close()

    def test_time_machine_transitions_clear_waterfall_and_preserve_replay_scroll(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.HISTS = {};
                        window.TM_HISTS = {};
                        window.M = {
                            ts: simNow / 1000,
                            state: {},
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:dd:ee:01", ssid: "LIVE_AP", mhz: 2437, chan: 6, rssi: -48, first: simNow / 1000 - 60, last: simNow / 1000 }
                            ],
                            cells: []
                        };
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "LIVE_AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ];

                        function countLitPixels() {
                            var wctx = window.HUD_WF.getContext("2d");
                            var d = wctx.getImageData(0, 0, window.HUD_WF.width, window.HUD_WF.height).data;
                            var lit = 0;
                            for (var p = 0; p < d.length; p += 4) {
                                if (d[p] > 0 || d[p + 1] > 0 || d[p + 2] > 0) lit++;
                            }
                            return lit;
                        }

                        // 1. Accumulate live waterfall pixels
                        window.hudScopeLoop();
                        var wfStepMs = Math.ceil(10000 / window.HUD_WF.height);
                        window.HUD_WF_TS = simNow;
                        for (var k = 0; k < 4; k++) {
                            simNow += wfStepMs;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var liveLit = countLitPixels();

                        // 2. Scrub to -16m where HUD_CONS is empty -> must clear HUD_WF to 0 lit pixels
                        window.tmSet(16);
                        window.HUD_CONS = [];
                        simNow += wfStepMs;
                        window.hudScopeLoop();
                        var afterScrubLit = countLitPixels();
                        var afterScrubTs = window.HUD_WF_TS;

                        // 3. Continuous playback ticks (fromPlay=true) must keep scrolling replay rows without wiping
                        window.TM.play = true;
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "REPLAY_AP", type: "WIFI BSS", mhz: 2437, sig: -50 }
                        ];
                        simNow += wfStepMs;
                        window.hudScopeLoop();
                        var replayAfterStep1 = countLitPixels();

                        window.tmSet(18, true);
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "REPLAY_AP", type: "WIFI BSS", mhz: 2437, sig: -50 }
                        ];
                        var replayRightAfterFromPlay = countLitPixels();
                        simNow += wfStepMs;
                        window.hudScopeLoop();
                        var replayAfterStep2 = countLitPixels();

                        // 4. tmLive() clears replay pixels before returning to LIVE
                        window.tmLive();
                        var afterTmLiveLit = countLitPixels();

                        // 5. tmSet(0) also clears replay pixels before returning to LIVE
                        window.tmSet(12);
                        window.TM.play = true;
                        window.HUD_CONS = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "REPLAY_AP", type: "WIFI BSS", mhz: 2437, sig: -50 }
                        ];
                        simNow += wfStepMs;
                        window.hudScopeLoop();
                        var beforeTmSetZeroLit = countLitPixels();
                        window.tmSet(0);
                        var afterTmSetZeroLit = countLitPixels();

                        return {
                            liveLit: liveLit,
                            afterScrubLit: afterScrubLit,
                            afterScrubTs: afterScrubTs,
                            replayAfterStep1: replayAfterStep1,
                            replayRightAfterFromPlay: replayRightAfterFromPlay,
                            replayAfterStep2: replayAfterStep2,
                            afterTmLiveLit: afterTmLiveLit,
                            beforeTmSetZeroLit: beforeTmSetZeroLit,
                            afterTmSetZeroLit: afterTmSetZeroLit
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertGreater(res["liveLit"], 0)
            self.assertEqual(res["afterScrubLit"], 0)
            self.assertGreater(res["replayAfterStep1"], 0)
            self.assertEqual(res["replayRightAfterFromPlay"], res["replayAfterStep1"])
            self.assertGreater(res["replayAfterStep2"], res["replayAfterStep1"])
            self.assertEqual(res["afterTmLiveLit"], 0)
            self.assertGreater(res["beforeTmSetZeroLit"], 0)
            self.assertEqual(res["afterTmSetZeroLit"], 0)
        finally:
            ctx.close()

    def test_pause_stale_cached_replay_and_resume_scroll_gating(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };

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
                        performance.now = origPerfNow;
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

    def test_hot_callout_priority_under_strong_emitters_and_hover_precedence(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1920, "height": 900})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };

                    function captureCallouts() {
                        var scopeCanvas = document.getElementById("hudScopeC");
                        var tags = [];
                        var boxes = [];
                        var lastBox = null;
                        CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                            if (this.canvas === scopeCanvas && lastBox && x === lastBox.x + 7 && y === lastBox.y + 12) {
                                tags.push(String(txt));
                            }
                            return origFillText.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            var fl = String(this.fillStyle).toLowerCase();
                            if (this.canvas === scopeCanvas && h === 28 && w >= 48 && w <= 160 && (fl === "#e21b79" || fl === "#0a101d")) {
                                lastBox = { x: x, y: y, w: w, h: h, hot: fl === "#e21b79", fill: fl };
                                boxes.push(lastBox);
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        try {
                            simNow += 50;
                            window.hudScopeLoop();
                        } finally {
                            CanvasRenderingContext2D.prototype.fillText = origFillText;
                            CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        }
                        return { tags: tags, boxes: boxes };
                    }

                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;

                        // Scenario A: 7 strong non-hot emitters + weaker watched (-78) and hovered (-82)
                        window.WATCH = { "w:watch:01": 1 };
                        window.HUD_HOVER = "w:hover:01";
                        window.HUD_CONS = [
                            { skey: "l:strong:1", id: "STRONG_1", type: "LTE", mhz: 750, sig: -40 },
                            { skey: "l:strong:2", id: "STRONG_2", type: "LTE", mhz: 1900, sig: -42 },
                            { skey: "w:strong:3", id: "STRONG_3", type: "WIFI BSS", mhz: 2412, sig: -44 },
                            { skey: "w:strong:4", id: "STRONG_4", type: "WIFI BSS", mhz: 2462, sig: -46 },
                            { skey: "w:strong:5", id: "STRONG_5", type: "WIFI BSS", mhz: 5180, sig: -48 },
                            { skey: "w:strong:6", id: "STRONG_6", type: "WIFI BSS", mhz: 5500, sig: -50 },
                            { skey: "w:strong:7", id: "STRONG_7", type: "WIFI BSS", mhz: 5745, sig: -52 },
                            { skey: "w:watch:01", id: "WATCHED_AP", type: "WIFI BSS", mhz: 2437, sig: -78 },
                            { skey: "w:hover:01", id: "HOVERED_AP", type: "WIFI BSS", mhz: 5300, sig: -82 }
                        ];
                        var scenA = captureCallouts();
                        var peaksOrderA = window.HUD_PEAKS.map(function(p) { return p.sig; });

                        // Scenario B: 7 watched emitters + 1 weaker hovered unwatched emitter
                        window.WATCH = {
                            "l:w1": 1, "l:w2": 1, "w:w3": 1, "w:w4": 1, "w:w5": 1, "w:w6": 1, "w:w7": 1
                        };
                        window.HUD_HOVER = "w:hov:win";
                        window.HUD_CONS = [
                            { skey: "l:w1", id: "W_1", type: "LTE", mhz: 750, sig: -45 },
                            { skey: "l:w2", id: "W_2", type: "LTE", mhz: 1850, sig: -50 },
                            { skey: "w:w3", id: "W_3", type: "WIFI BSS", mhz: 2412, sig: -55 },
                            { skey: "w:w4", id: "W_4", type: "WIFI BSS", mhz: 2462, sig: -60 },
                            { skey: "w:w5", id: "W_5", type: "WIFI BSS", mhz: 5180, sig: -65 },
                            { skey: "w:w6", id: "W_6", type: "WIFI BSS", mhz: 5500, sig: -70 },
                            { skey: "w:w7", id: "W_7", type: "WIFI BSS", mhz: 5745, sig: -75 },
                            { skey: "w:hov:win", id: "HOVER_WIN", type: "WIFI BSS", mhz: 5300, sig: -85 }
                        ];
                        var scenB = captureCallouts();

                        // Scenario C: weaker hot targets with <hidden> and empty SSID amid 7 strong non-hot emitters
                        window.WATCH = { "w:hid:1": 1 };
                        window.HUD_HOVER = "w:emp:1";
                        window.HUD_CONS = [
                            { skey: "l:s1", id: "S1", type: "LTE", mhz: 750, sig: -40 },
                            { skey: "l:s2", id: "S2", type: "LTE", mhz: 1850, sig: -42 },
                            { skey: "w:s3", id: "S3", type: "WIFI BSS", mhz: 2412, sig: -44 },
                            { skey: "w:s4", id: "S4", type: "WIFI BSS", mhz: 2462, sig: -46 },
                            { skey: "w:s5", id: "S5", type: "WIFI BSS", mhz: 5180, sig: -48 },
                            { skey: "w:s6", id: "S6", type: "WIFI BSS", mhz: 5500, sig: -50 },
                            { skey: "w:s7", id: "S7", type: "WIFI BSS", mhz: 5745, sig: -52 },
                            { skey: "w:hid:1", id: "<hidden>", type: "WIFI BSS", mhz: 2437, sig: -79 },
                            { skey: "w:emp:1", id: "", type: "WIFI BSS", mhz: 5300, sig: -83 }
                        ];
                        var scenC = captureCallouts();

                        // Scenario D: two adjacent hot targets attempt altFlip to avoid overlapping boxes
                        window.WATCH = { "w:adj:1": 1, "w:adj:2": 1 };
                        window.HUD_HOVER = null;
                        window.HUD_CONS = [
                            { skey: "w:adj:1", id: "ADJ_HOT_1", type: "WIFI BSS", mhz: 2437, sig: -55 },
                            { skey: "w:adj:2", id: "ADJ_HOT_2", type: "WIFI BSS", mhz: 2437, sig: -60 }
                        ];
                        var scenD = captureCallouts();

                        return {
                            scenA: scenA,
                            peaksOrderA: peaksOrderA,
                            scenB: scenB,
                            scenC: scenC,
                            scenD: scenD
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            # Scenario A assertions
            tags_a = res["scenA"]["tags"]
            boxes_a = res["scenA"]["boxes"]
            self.assertEqual(len(tags_a), 6, f"Expected 6 callouts, got {tags_a}")
            self.assertIn("[LOCK] WATCHED_AP", tags_a)
            self.assertIn("[LOCK] HOVERED_AP", tags_a)
            # Non-hot callouts must paint before hot [LOCK] callouts
            hot_flags_a = [t.startswith("[LOCK]") for t in tags_a]
            first_hot_idx = hot_flags_a.index(True)
            self.assertTrue(
                all(hot_flags_a[first_hot_idx:]),
                f"Expected all [LOCK] callouts painted after non-hot callouts, got {tags_a}",
            )
            self.assertEqual(len(boxes_a), 6)
            self.assertEqual(
                res["peaksOrderA"],
                sorted(res["peaksOrderA"], reverse=True),
                "HUD_PEAKS must remain strictly sorted by descending sig",
            )

            # Scenario B assertions: HUD_HOVER takes slot 1, 5 strongest watched take slots 2..6
            tags_b = res["scenB"]["tags"]
            self.assertEqual(len(tags_b), 6, f"Expected 6 callouts, got {tags_b}")
            self.assertIn("[LOCK] HOVER_WIN", tags_b)
            for idx in range(1, 6):
                self.assertIn(f"[LOCK] W_{idx}", tags_b)
            self.assertNotIn("[LOCK] W_6", tags_b)
            self.assertNotIn("[LOCK] W_7", tags_b)
            self.assertEqual(
                tags_b[0],
                "[LOCK] HOVER_WIN",
                f"Hovered target should take first hot slot in priority order, got {tags_b}",
            )

            # Scenario C assertions: hidden/empty SSID hot targets are not skipped
            tags_c = res["scenC"]["tags"]
            self.assertEqual(len(tags_c), 6)
            self.assertIn("[LOCK] <hidden>", tags_c)
            self.assertIn("[LOCK] ", tags_c)

            # Scenario D assertions: adjacent hot boxes separate via altFlip without overlap
            boxes_d = res["scenD"]["boxes"]
            self.assertEqual(len(boxes_d), 2)
            b0, b1 = sorted(boxes_d, key=lambda b: b["x"])
            self.assertLessEqual(
                b0["x"] + b0["w"],
                b1["x"],
                f"Expected adjacent hot callout boxes to separate via altFlip, got {boxes_d}",
            )
        finally:
            ctx.close()

    def test_dpr_backing_band_clamping_and_adjacent_channel_preservation(self):
        for vw, vh in ((390, 844), (430, 932), (1280, 800)):
            with self.subTest(viewport=f"{vw}x{vh}@2x"):
                ctx, page, errors = self._open_hud_page(
                    viewport={"width": vw, "height": vh}, dpr=2
                )
                try:
                    res = page.evaluate(
                        """() => {
                            var origDateNow = Date.now;
                            var origPerfNow = performance.now;
                            var simNow = 1766000000000;
                            Date.now = function() { return simNow; };
                            performance.now = function() { return simNow; };
                            try {
                                window.VIEW = "hud";
                                window.TM.on = false;
                                window.TM.play = false;
                                window.IS_CACHED = false;
                                window.lastMsg = simNow;
                                window.HUD_HOVER = null;
                                window.WATCH = {};
                                window.HUD_CONS = [];
                                window.hudScopeLoop();

                                var sc = document.getElementById("hudScopeC");
                                var dpr = sc._dpr;
                                var W = window.HUD_SCOPE_PLOT.W;
                                var H = window.HUD_SCOPE_PLOT.H;
                                var SH = window.HUD_SCOPE_PLOT.SH;
                                var WH = H - SH - 2;
                                var pL = window.HUD_SCOPE_PLOT.pL;
                                var pR = window.HUD_SCOPE_PLOT.pR;
                                var pW = pR - pL;
                                var bd1 = pL + (30 / (window.HUD_BINS - 1)) * pW;
                                var bd2 = pL + (70 / (window.HUD_BINS - 1)) * pW;
                                var wfStepMs = Math.ceil(10000 / WH);

                                function countLit(ctx, x0, y0, w, h) {
                                    if (w <= 0 || h <= 0) return 0;
                                    var d = ctx.getImageData(x0, y0, w, h).data;
                                    var n = 0;
                                    for (var i = 0; i < d.length; i += 4) {
                                        if (d[i] > 0 || d[i + 1] > 0 || d[i + 2] > 0) n++;
                                    }
                                    return n;
                                }

                                function countCyan(ctx, x0, y0, w, h) {
                                    if (w <= 0 || h <= 0) return 0;
                                    var d = ctx.getImageData(x0, y0, w, h).data;
                                    var n = 0;
                                    for (var i = 0; i < d.length; i += 4) {
                                        if (d[i + 1] > 60 && d[i + 2] > 60 && d[i] < 80) n++;
                                    }
                                    return n;
                                }

                                function countMagenta(ctx, x0, y0, w, h) {
                                    if (w <= 0 || h <= 0) return 0;
                                    var d = ctx.getImageData(x0, y0, w, h).data;
                                    var n = 0;
                                    for (var i = 0; i < d.length; i += 4) {
                                        if (d[i] > 120 && d[i + 1] < 60 && d[i + 2] > 60) n++;
                                    }
                                    return n;
                                }

                                var wctx = window.HUD_WF.getContext("2d");
                                var sctx = sc.getContext("2d");
                                var bandBleeds = {};

                                // 1. Band-edge emitters (normal, watched, hovered) must never bleed across pL, bd1, bd2, pR
                                var edgeCases = [
                                    {
                                        name: "bandA_max_watched",
                                        cons: [{ skey: "c:edgeA", id: "EDGE_A", type: "LTE CELL", mhz: 2690, sig: -42 }],
                                        watch: { "c:edgeA": 1 },
                                        hover: null,
                                        forbidden: [
                                            [0, Math.floor(pL * dpr)],
                                            [Math.ceil(bd1 * dpr), window.HUD_WF.width - Math.ceil(bd1 * dpr)]
                                        ]
                                    },
                                    {
                                        name: "bandB_min_watched",
                                        cons: [{ skey: "w:edgeB1", id: "EDGE_B1", type: "WIFI BSS", mhz: 2400, sig: -42 }],
                                        watch: { "w:edgeB1": 1 },
                                        hover: null,
                                        forbidden: [
                                            [0, Math.floor(bd1 * dpr)],
                                            [Math.ceil(bd2 * dpr), window.HUD_WF.width - Math.ceil(bd2 * dpr)]
                                        ]
                                    },
                                    {
                                        name: "bandB_max_normal_and_hover",
                                        cons: [{ skey: "w:edgeB2", id: "EDGE_B2", type: "WIFI BSS", mhz: 2485, sig: -42 }],
                                        watch: {},
                                        hover: "w:edgeB2",
                                        forbidden: [
                                            [0, Math.floor(bd1 * dpr)],
                                            [Math.ceil(bd2 * dpr), window.HUD_WF.width - Math.ceil(bd2 * dpr)]
                                        ]
                                    },
                                    {
                                        name: "bandC_min_watched",
                                        cons: [{ skey: "w:edgeC1", id: "EDGE_C1", type: "WIFI BSS", mhz: 5150, sig: -42 }],
                                        watch: { "w:edgeC1": 1 },
                                        hover: null,
                                        forbidden: [
                                            [0, Math.floor(bd2 * dpr)],
                                            [Math.ceil(pR * dpr), window.HUD_WF.width - Math.ceil(pR * dpr)]
                                        ]
                                    }
                                ];

                                for (var ec = 0; ec < edgeCases.length; ec++) {
                                    var tc = edgeCases[ec];
                                    window.hudWfClear();
                                    window.WATCH = tc.watch;
                                    window.HUD_HOVER = tc.hover;
                                    window.HUD_CONS = tc.cons;
                                    simNow += wfStepMs * 2;
                                    window.lastMsg = simNow;
                                    window.hudScopeLoop();
                                    var wfBleed = 0;
                                    for (var fi = 0; fi < tc.forbidden.length; fi++) {
                                        wfBleed += countLit(wctx, tc.forbidden[fi][0], 0, tc.forbidden[fi][1], Math.round(4 * dpr));
                                    }
                                    var hoverBleed = 0;
                                    if (tc.hover) {
                                        // Check main canvas in Band C area right of bd2 for magenta hover bleed
                                        var wfTopPx = Math.round((SH + 2) * dpr);
                                        var wfHPx = Math.round(WH * dpr);
                                        hoverBleed = countMagenta(sctx, Math.ceil((bd2 + 1) * dpr), wfTopPx, window.HUD_WF.width - Math.ceil((bd2 + 1) * dpr), wfHPx);
                                    }
                                    bandBleeds[tc.name] = { wfBleed: wfBleed, hoverBleed: hoverBleed };
                                }

                                // 2. Adjacent channel preservation next to a watched lock
                                window.hudWfClear();
                                window.HUD_HOVER = null;
                                window.WATCH = {};
                                window.HUD_CONS = [
                                    { skey: "w:adj:ch7", id: "ADJ_CH7", type: "WIFI BSS", mhz: 2442, sig: -52 }
                                ];
                                simNow += wfStepMs * 2;
                                window.lastMsg = simNow;
                                window.hudScopeLoop();
                                var adjBaselineCyan = countCyan(wctx, 0, 0, window.HUD_WF.width, Math.round(4 * dpr));

                                window.hudWfClear();
                                window.WATCH = { "w:watch:ch6": 1 };
                                window.HUD_CONS = [
                                    { skey: "w:watch:ch6", id: "WATCH_CH6", type: "WIFI BSS", mhz: 2437, sig: -45 },
                                    { skey: "w:adj:ch7", id: "ADJ_CH7", type: "WIFI BSS", mhz: 2442, sig: -52 }
                                ];
                                simNow += wfStepMs * 2;
                                window.lastMsg = simNow;
                                window.hudScopeLoop();
                                var adjWithWatchCyan = countCyan(wctx, 0, 0, window.HUD_WF.width, Math.round(4 * dpr));
                                var watchMagentaPx = countMagenta(wctx, 0, 0, window.HUD_WF.width, Math.round(4 * dpr));

                                // 3. hudWfClear must clear full 2x backing buffer after DPR transform
                                window.hudWfClear();
                                var litAfterClear = countLit(wctx, 0, 0, window.HUD_WF.width, window.HUD_WF.height);

                                return {
                                    dpr: dpr,
                                    wfDpr: window.HUD_WF._dpr,
                                    wfDims: [window.HUD_WF.width, window.HUD_WF.height],
                                    expectedWfDims: [Math.round(W * dpr), Math.round(WH * dpr)],
                                    scWidth: sc.width,
                                    bandBleeds: bandBleeds,
                                    adjBaselineCyan: adjBaselineCyan,
                                    adjWithWatchCyan: adjWithWatchCyan,
                                    watchMagentaPx: watchMagentaPx,
                                    litAfterClear: litAfterClear
                                };
                            } finally {
                                performance.now = origPerfNow;
                                Date.now = origDateNow;
                            }
                        }"""
                    )

                    self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
                    self.assertEqual(res["dpr"], 2)
                    self.assertEqual(res["wfDpr"], 2)
                    self.assertEqual(res["wfDims"], res["expectedWfDims"])
                    self.assertEqual(res["wfDims"][0], res["scWidth"])

                    for case_name, bleed in res["bandBleeds"].items():
                        self.assertEqual(
                            bleed["wfBleed"],
                            0,
                            f"{case_name} bled {bleed['wfBleed']} px across band divider in HUD_WF",
                        )
                        self.assertEqual(
                            bleed["hoverBleed"],
                            0,
                            f"{case_name} bled {bleed['hoverBleed']} hover px across band divider",
                        )

                    self.assertGreater(res["adjBaselineCyan"], 0)
                    self.assertEqual(
                        res["adjWithWatchCyan"],
                        res["adjBaselineCyan"],
                        f"Watched lock erased adjacent channel pixels: {res['adjWithWatchCyan']} vs {res['adjBaselineCyan']}",
                    )
                    self.assertGreater(res["watchMagentaPx"], 0)
                    self.assertEqual(res["litAfterClear"], 0)
                finally:
                    ctx.close()

    def test_resume_after_view_switch_hidden_reconnect_and_frame_stall(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origHiddenDesc = Object.getOwnPropertyDescriptor(Document.prototype, "hidden")
                        || Object.getOwnPropertyDescriptor(document, "hidden");
                    var simNow = 1766000000000;
                    var simHidden = false;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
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
                        performance.now = origPerfNow;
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

    def test_sleep_mode_waterfall_telemetry_gating_and_isolation(self):
        for dpr in (1, 2):
            with self.subTest(dpr=dpr):
                ctx, page, errors = self._open_hud_page(dpr=dpr)
                try:
                    res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        if (typeof window.pauseLiveLink === "function") window.pauseLiveLink();
                        window.VIEW = "hud";
                        window.SCENE = "sleep";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.WATCH = { "w:aa:bb:cc:dd:ee:01": 1 };
                        var cons = [
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "SLEEP_LOCK", type: "WIFI BSS", mhz: 2437, sig: -46 },
                            { skey: "w:22:33:44:55:66:02", id: "SLEEP_PEER", type: "WIFI BSS", mhz: 5180, sig: -58 }
                        ];

                        window.HUD_CONS = cons;
                        window.hudScopeLoop();
                        window.hudWfClear();
                        var dirtyAfterClear = window.HUD_WF_DIRTY;

                        var wf = window.HUD_WF;
                        var wctx = wf.getContext("2d");
                        var wfDpr = (typeof wf._dpr === "number" && wf._dpr > 0) ? wf._dpr : 1;
                        var WH = wf._logH || wf.height;
                        var stepTickMs = Math.ceil(10000 / WH);

                        function countAllLit() {
                            var curWf = window.HUD_WF;
                            var c = curWf.getContext("2d");
                            var d = c.getImageData(0, 0, curWf.width, curWf.height).data;
                            var n = 0;
                            for (var p = 0; p < d.length; p += 4) {
                                if (d[p] > 0 || d[p + 1] > 0 || d[p + 2] > 0) n++;
                            }
                            return n;
                        }

                        function wfChecksum() {
                            var curWf = window.HUD_WF;
                            var c = curWf.getContext("2d");
                            var d = c.getImageData(0, 0, curWf.width, curWf.height).data;
                            var sum = 0;
                            for (var p = 0; p < d.length; p++) {
                                sum = (sum * 31 + d[p]) % 1000000007;
                            }
                            return sum;
                        }

                        function findPeakX(skey) {
                            for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                                if (window.HUD_PEAKS[i].c.skey === skey) {
                                    return Math.round(window.HUD_PEAKS[i].x * wfDpr);
                                }
                            }
                            return -1;
                        }

                        function countColLitRows(sampleX, fromY, toY) {
                            var curWf = window.HUD_WF;
                            var c = curWf.getContext("2d");
                            var n = 0;
                            for (var y = fromY; y < toY; y++) {
                                var d = c.getImageData(sampleX, y, 1, 1).data;
                                if (d[0] > 10 || d[1] > 10 || d[2] > 10) n++;
                            }
                            return n;
                        }

                        // 1. Five consecutive Sleep-mode snapshots spaced 2000ms apart (WS cadence)
                        var sleep2sLit = [];
                        var sleep2sDirtyAfter = [];
                        for (var s2 = 0; s2 < 5; s2++) {
                            simNow += 2000;
                            window.lastMsg = simNow;
                            window.updateHudScope(cons);
                            window.hudScopeLoop();
                            sleep2sLit.push(countAllLit());
                            sleep2sDirtyAfter.push(window.HUD_WF_DIRTY);
                        }

                        // 2. Sleep-mode snapshots spaced 3000ms apart (HTTP fallback cadence)
                        window.hudWfClear();
                        var sleep3sLit = [];
                        for (var s3 = 0; s3 < 2; s3++) {
                            simNow += 3000;
                            window.lastMsg = simNow;
                            window.updateHudScope(cons);
                            window.hudScopeLoop();
                            sleep3sLit.push(countAllLit());
                        }

                        // 3. Pointer hover transitions spaced 300ms apart in Sleep mode must not paint or advance HUD_WF_TS
                        var beforeHoverChecksum = wfChecksum();
                        var beforeHoverTs = window.HUD_WF_TS;
                        var peerPeakX = findPeakX("w:22:33:44:55:66:02");
                        var hoverStates = ["w:22:33:44:55:66:02", null, "w:22:33:44:55:66:02"];
                        for (var hv = 0; hv < hoverStates.length; hv++) {
                            simNow += 300;
                            window.HUD_HOVER = hoverStates[hv];
                            window.hudScopeLoop();
                        }
                        var afterHoverChecksum = wfChecksum();
                        var afterHoverTs = window.HUD_WF_TS;
                        var scopeC = document.getElementById("hudScopeC");
                        var sctx = scopeC.getContext("2d");
                        var sdpr = (typeof scopeC._dpr === "number" && scopeC._dpr > 0) ? scopeC._dpr : 1;
                        var hoverGuidePx = sctx.getImageData(
                            peerPeakX,
                            Math.round((window.HUD_SCOPE_PLOT.SH + 2 + Math.floor(WH / 2)) * sdpr),
                            1,
                            1
                        ).data;
                        window.HUD_HOVER = null;

                        // 4. Canvas resize in Sleep mode without new telemetry stays blank until next updateHudScope
                        window.HUD_WF._logW = -1;
                        simNow += 500;
                        window.hudScopeLoop();
                        var afterResizeBlankLit = countAllLit();
                        simNow += 2000;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var afterResizeNextTelemetryLit = countAllLit();

                        // 5. Sleep-mode gap > 5000ms fills a black anti-extrusion gap, paints top 1 logical row, and resets HUD_WF_TS
                        var sleepGapMs = 6000;
                        var sleepExpectedGapRows = Math.min(WH, Math.floor(sleepGapMs / (10000 / WH)));
                        var sleepGapPxRows = Math.min(wf.height, Math.round(sleepExpectedGapRows * wfDpr));
                        var sleepTopRowPx = Math.round(1 * wfDpr);
                        simNow += sleepGapMs;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var peerXAfterResize = findPeakX("w:22:33:44:55:66:02");
                        var sleepGapTopPaintedLit = countColLitRows(peerXAfterResize, 0, sleepTopRowPx);
                        var sleepGapBelowTopLit = countColLitRows(peerXAfterResize, sleepTopRowPx, sleepGapPxRows);
                        var sleepGapTsMatched = (window.HUD_WF_TS === simNow);

                        // Consecutive 6000ms Sleep-mode update keeps HUD_WF lit with black gap rows below the fresh top row
                        simNow += sleepGapMs;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var sleepSecondGapTopPaintedLit = countColLitRows(peerXAfterResize, 0, sleepTopRowPx);
                        var sleepSecondGapBelowTopLit = countColLitRows(peerXAfterResize, sleepTopRowPx, sleepGapPxRows);
                        var sleepSecondGapTsMatched = (window.HUD_WF_TS === simNow);
                        var sleepSecondGapAllLit = countAllLit();

                        simNow += 2000;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var sleepPostGapTopLit = countColLitRows(peerXAfterResize, 0, Math.max(1, Math.round(2 * wfDpr)));

                        // 6. Non-Sleep (Patrol) stall > 1000ms (1500ms) still triggers the 1000ms anti-extrusion cutoff
                        window.SCENE = "patrol";
                        window.hudWfClear();
                        simNow += stepTickMs;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var patrolSeedLit = countColLitRows(peerXAfterResize, 0, Math.max(1, Math.round(1 * wfDpr)));
                        var patrolStallMs = 1500;
                        var patrolExpectedGapRows = Math.min(WH, Math.floor(patrolStallMs / (10000 / WH)));
                        simNow += patrolStallMs;
                        window.lastMsg = simNow;
                        window.updateHudScope(cons);
                        window.hudScopeLoop();
                        var patrolStallGapLit = countColLitRows(peerXAfterResize, 0, Math.round(patrolExpectedGapRows * wfDpr));
                        var patrolStallTsMatched = (window.HUD_WF_TS === simNow);
                        var patrolDirtyAfter = window.HUD_WF_DIRTY;

                        return {
                            dirtyAfterClear: dirtyAfterClear,
                            sleep2sLit: sleep2sLit,
                            sleep2sDirtyAfter: sleep2sDirtyAfter,
                            sleep3sLit: sleep3sLit,
                            hoverUnchanged: beforeHoverChecksum === afterHoverChecksum,
                            hoverTsUnchanged: beforeHoverTs === afterHoverTs,
                            hoverGuideR: hoverGuidePx[0],
                            afterResizeBlankLit: afterResizeBlankLit,
                            afterResizeNextTelemetryLit: afterResizeNextTelemetryLit,
                            sleepExpectedGapRows: sleepExpectedGapRows,
                            sleepTopRowPx: sleepTopRowPx,
                            sleepGapTopPaintedLit: sleepGapTopPaintedLit,
                            sleepGapBelowTopLit: sleepGapBelowTopLit,
                            sleepGapTsMatched: sleepGapTsMatched,
                            sleepSecondGapTopPaintedLit: sleepSecondGapTopPaintedLit,
                            sleepSecondGapBelowTopLit: sleepSecondGapBelowTopLit,
                            sleepSecondGapTsMatched: sleepSecondGapTsMatched,
                            sleepSecondGapAllLit: sleepSecondGapAllLit,
                            sleepPostGapTopLit: sleepPostGapTopLit,
                            patrolSeedLit: patrolSeedLit,
                            patrolExpectedGapRows: patrolExpectedGapRows,
                            patrolStallGapLit: patrolStallGapLit,
                            patrolStallTsMatched: patrolStallTsMatched,
                            patrolDirtyAfter: patrolDirtyAfter
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )

                    self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
                    self.assertFalse(res["dirtyAfterClear"])
                    # 1. 2000ms Sleep snapshots stay live and populated
                    self.assertEqual(len(res["sleep2sLit"]), 5)
                    for idx, lit in enumerate(res["sleep2sLit"]):
                        self.assertGreater(lit, 0, f"Sleep 2s snapshot {idx} blacked out HUD_WF")
                    self.assertEqual(res["sleep2sDirtyAfter"], [False] * 5)
                    self.assertGreater(res["sleep2sLit"][-1], res["sleep2sLit"][0])
                    # 2. 3000ms HTTP fallback cadence paints and grows
                    self.assertGreater(res["sleep3sLit"][0], 0)
                    self.assertGreater(res["sleep3sLit"][1], res["sleep3sLit"][0])
                    # 3. Hover transitions in Sleep mode leave HUD_WF and HUD_WF_TS untouched
                    self.assertTrue(res["hoverUnchanged"])
                    self.assertTrue(res["hoverTsUnchanged"])
                    self.assertGreater(res["hoverGuideR"], 20)
                    # 4. Resize in Sleep mode without telemetry stays blank until next updateHudScope
                    self.assertEqual(res["afterResizeBlankLit"], 0)
                    self.assertGreater(res["afterResizeNextTelemetryLit"], 0)
                    # 5. Sleep gap > 5000ms paints top 1 logical row, leaves gap rows below black, and stays lit across consecutive 6000ms updates
                    self.assertGreater(res["sleepExpectedGapRows"], 20)
                    self.assertEqual(res["sleepTopRowPx"], dpr)
                    self.assertEqual(res["sleepGapTopPaintedLit"], res["sleepTopRowPx"])
                    self.assertEqual(res["sleepGapBelowTopLit"], 0)
                    self.assertTrue(res["sleepGapTsMatched"])
                    self.assertEqual(res["sleepSecondGapTopPaintedLit"], res["sleepTopRowPx"])
                    self.assertEqual(res["sleepSecondGapBelowTopLit"], 0)
                    self.assertTrue(res["sleepSecondGapTsMatched"])
                    self.assertGreater(res["sleepSecondGapAllLit"], 0)
                    self.assertGreater(res["sleepPostGapTopLit"], 0)
                    # 6. Patrol stall > 1000ms still triggers 1000ms anti-extrusion black gap
                    self.assertGreater(res["patrolSeedLit"], 0)
                    self.assertGreater(res["patrolExpectedGapRows"], 5)
                    self.assertEqual(res["patrolStallGapLit"], 0)
                    self.assertTrue(res["patrolStallTsMatched"])
                    self.assertFalse(res["patrolDirtyAfter"])
                finally:
                    ctx.close()

    def test_sleep_returns_and_paused_tm_scrub_seed_top_waterfall_row(self):
        for dpr in (1, 2):
            with self.subTest(dpr=dpr):
                ctx, page, errors = self._open_hud_page(dpr=dpr)
                try:
                    res = page.evaluate(
                        """() => {
                            var origDateNow = Date.now;
                            var origPerfNow = performance.now;
                            var origRAF = window.requestAnimationFrame;
                            var origHiddenDesc = Object.getOwnPropertyDescriptor(Document.prototype, "hidden")
                                || Object.getOwnPropertyDescriptor(document, "hidden");
                            var simNow = 1766100000000;
                            var simMono = 60000;
                            var simHidden = false;
                            Date.now = function() { return simNow; };
                            performance.now = function() { return simMono; };
                            window.requestAnimationFrame = function() { return 0; };
                            Object.defineProperty(document, "hidden", {
                                configurable: true,
                                get: function() { return simHidden; }
                            });

                            try {
                                if (typeof window.pauseLiveLink === "function") window.pauseLiveLink();
                                window.VIEW = "hud";
                                window.SCENE = "sleep";
                                window.TM.on = false;
                                window.TM.play = false;
                                window.IS_CACHED = false;
                                window.lastMsg = simNow;
                                window.HUD_HOVER = null;
                                window.WATCH = { "w:aa:bb:cc:dd:ee:01": 1 };
                                var tSec = simNow / 1000;
                                window.HISTS = {
                                    "w:aa:bb:cc:dd:ee:01": [[tSec - 960, -48], [tSec - 900, -46]],
                                    "w:22:33:44:55:66:02": [[tSec - 960, -60], [tSec - 900, -58]]
                                };
                                window.TM_HISTS = null;
                                window.M = {
                                    ts: tSec,
                                    state: {},
                                    watchdog: { alerts: [] },
                                    wifi: [
                                        { bssid: "aa:bb:cc:dd:ee:01", ssid: "SLEEP_LOCK", mhz: 2437, chan: 6, rssi: -46, first: tSec - 3600, last: tSec },
                                        { bssid: "22:33:44:55:66:02", ssid: "SLEEP_PEER", mhz: 5180, chan: 36, rssi: -58, first: tSec - 3600, last: tSec }
                                    ],
                                    cells: []
                                };
                                var cons = [
                                    { skey: "w:aa:bb:cc:dd:ee:01", id: "SLEEP_LOCK", type: "WIFI BSS", mhz: 2437, sig: -46 },
                                    { skey: "w:22:33:44:55:66:02", id: "SLEEP_PEER", type: "WIFI BSS", mhz: 5180, sig: -58 }
                                ];

                                window.resetHudScopeHistory();
                                window.HUD_LAST_TS = 0;
                                window.HUD_RAF = 0;
                                window.render();
                                simNow += 2000;
                                simMono += 2000;
                                window.lastMsg = simNow;
                                window.hudScopeLoop();

                                var wf = window.HUD_WF;
                                var wfDpr = (typeof wf._dpr === "number" && wf._dpr > 0) ? wf._dpr : 1;
                                var WH = wf._logH || wf.height;
                                var topRowPx = Math.round(1 * wfDpr);

                                function countRowsLit(fromY, toY) {
                                    var curWf = window.HUD_WF;
                                    var c = curWf.getContext("2d");
                                    var y0 = Math.max(0, fromY);
                                    var y1 = Math.min(curWf.height, toY);
                                    if (y1 <= y0) return 0;
                                    var d = c.getImageData(0, y0, curWf.width, y1 - y0).data;
                                    var n = 0;
                                    for (var p = 0; p < d.length; p += 4) {
                                        if (d[p] > 10 || d[p + 1] > 10 || d[p + 2] > 10) n++;
                                    }
                                    return n;
                                }

                                // 1. SLEEP 1500ms short absence return: row 0 seeded, gap rows below black, older rows shifted, HUD_RAF === 0
                                var gapMs1500 = 1500;
                                var gapRows1500 = Math.min(WH, Math.floor(gapMs1500 / (10000 / WH)));
                                var gapPx1500 = Math.min(wf.height, Math.round(gapRows1500 * wfDpr));
                                window.setView("wifi");
                                simNow += gapMs1500;
                                simMono += gapMs1500;
                                window.lastMsg = simNow;
                                window.setView("hud");
                                window.hudScopeLoop();
                                var sleep1500Row0Lit = countRowsLit(0, topRowPx);
                                var sleep1500GapBelowLit = countRowsLit(topRowPx, gapPx1500);
                                var sleep1500ShiftedOldLit = countRowsLit(gapPx1500, wf.height);
                                var sleep1500Raf = window.HUD_RAF;
                                var sleep1500SeedAfter = window.HUD_WF_SEED;

                                // 2. SLEEP 5300ms long absence return: row 0 seeded, rows below row 0 black, HUD_RAF === 0
                                window.setView("alerts");
                                simNow += 5300;
                                simMono += 5300;
                                window.lastMsg = simNow;
                                window.setView("hud");
                                window.hudScopeLoop();
                                var sleep5300Row0Lit = countRowsLit(0, topRowPx);
                                var sleep5300BelowRow0Lit = countRowsLit(topRowPx, wf.height);
                                var sleep5300Raf = window.HUD_RAF;
                                var sleep5300SeedAfter = window.HUD_WF_SEED;

                                // 3. SLEEP hidden-tab return: row 0 seeded, rows below row 0 black, HUD_RAF === 0
                                simHidden = true;
                                document.dispatchEvent(new Event("visibilitychange"));
                                simNow += 1200;
                                simMono += 1200;
                                window.lastMsg = simNow;
                                simHidden = false;
                                document.dispatchEvent(new Event("visibilitychange"));
                                window.hudScopeLoop();
                                var sleepHiddenRow0Lit = countRowsLit(0, topRowPx);
                                var sleepHiddenBelowRow0Lit = countRowsLit(topRowPx, wf.height);
                                var sleepHiddenRaf = window.HUD_RAF;
                                var sleepHiddenSeedAfter = window.HUD_WF_SEED;

                                // 4. Paused Time Machine tmSet(15) scrub: row 0 seeded, rows below row 0 black, HUD_RAF === 0
                                window.tmSet(15);
                                window.hudScopeLoop();
                                var tmPausedRow0Lit = countRowsLit(0, topRowPx);
                                var tmPausedBelowRow0Lit = countRowsLit(topRowPx, wf.height);
                                var tmPausedRaf = window.HUD_RAF;
                                var tmPausedSeedAfter = window.HUD_WF_SEED;

                                // 5. Paused scrub with 0 carriers stays clean black (ZERO-MOCK)
                                window.hudWfClear();
                                window.HUD_CONS = [];
                                window.hudScopeLoop();
                                var tmEmptyLit = countRowsLit(0, wf.height);

                                // 6. Stale live telemetry (!wfPaused) must not seed row 0 on wfFrozen
                                window.TM.on = false;
                                window.TM.play = false;
                                window.IS_CACHED = true;
                                window.HUD_CONS = cons;
                                window.hudWfClear();
                                window.hudScopeLoop();
                                var staleFrozenLit = countRowsLit(0, wf.height);

                                return {
                                    topRowPx: topRowPx,
                                    gapPx1500: gapPx1500,
                                    sleep1500Row0Lit: sleep1500Row0Lit,
                                    sleep1500GapBelowLit: sleep1500GapBelowLit,
                                    sleep1500ShiftedOldLit: sleep1500ShiftedOldLit,
                                    sleep1500Raf: sleep1500Raf,
                                    sleep1500SeedAfter: sleep1500SeedAfter,
                                    sleep5300Row0Lit: sleep5300Row0Lit,
                                    sleep5300BelowRow0Lit: sleep5300BelowRow0Lit,
                                    sleep5300Raf: sleep5300Raf,
                                    sleep5300SeedAfter: sleep5300SeedAfter,
                                    sleepHiddenRow0Lit: sleepHiddenRow0Lit,
                                    sleepHiddenBelowRow0Lit: sleepHiddenBelowRow0Lit,
                                    sleepHiddenRaf: sleepHiddenRaf,
                                    sleepHiddenSeedAfter: sleepHiddenSeedAfter,
                                    tmPausedRow0Lit: tmPausedRow0Lit,
                                    tmPausedBelowRow0Lit: tmPausedBelowRow0Lit,
                                    tmPausedRaf: tmPausedRaf,
                                    tmPausedSeedAfter: tmPausedSeedAfter,
                                    tmEmptyLit: tmEmptyLit,
                                    staleFrozenLit: staleFrozenLit
                                };
                            } finally {
                                window.TM.on = false;
                                window.TM.play = false;
                                window.IS_CACHED = false;
                                if (origHiddenDesc) {
                                    Object.defineProperty(document, "hidden", origHiddenDesc);
                                } else {
                                    delete document.hidden;
                                }
                                window.requestAnimationFrame = origRAF;
                                performance.now = origPerfNow;
                                Date.now = origDateNow;
                            }
                        }"""
                    )

                    self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
                    self.assertEqual(res["topRowPx"], dpr)
                    self.assertGreater(res["gapPx1500"], res["topRowPx"])
                    # 1. SLEEP 1500ms absence
                    self.assertGreater(res["sleep1500Row0Lit"], 0)
                    self.assertEqual(res["sleep1500GapBelowLit"], 0)
                    self.assertGreater(res["sleep1500ShiftedOldLit"], 0)
                    self.assertEqual(res["sleep1500Raf"], 0)
                    self.assertFalse(res["sleep1500SeedAfter"])
                    # 2. SLEEP 5300ms absence
                    self.assertGreater(res["sleep5300Row0Lit"], 0)
                    self.assertEqual(res["sleep5300BelowRow0Lit"], 0)
                    self.assertEqual(res["sleep5300Raf"], 0)
                    self.assertFalse(res["sleep5300SeedAfter"])
                    # 3. SLEEP hidden-tab return
                    self.assertGreater(res["sleepHiddenRow0Lit"], 0)
                    self.assertEqual(res["sleepHiddenBelowRow0Lit"], 0)
                    self.assertEqual(res["sleepHiddenRaf"], 0)
                    self.assertFalse(res["sleepHiddenSeedAfter"])
                    # 4. Paused Time Machine tmSet(15) scrub
                    self.assertGreater(res["tmPausedRow0Lit"], 0)
                    self.assertEqual(res["tmPausedBelowRow0Lit"], 0)
                    self.assertEqual(res["tmPausedRaf"], 0)
                    self.assertFalse(res["tmPausedSeedAfter"])
                    # 5. Zero carriers stays clean black
                    self.assertEqual(res["tmEmptyLit"], 0)
                    # 6. Stale live telemetry stays untouched
                    self.assertEqual(res["staleFrozenLit"], 0)
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
