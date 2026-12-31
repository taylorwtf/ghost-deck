"""Regression tests for Operator Rig wall-clock dt timing and inactive state gating."""

import functools
import json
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


class TestOpRigStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        marker = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="
        start = cls.html.index(marker)
        end = cls.html.index("</script>", start)
        cls.op_iife = cls.html[start:end]
        cls.draw_body = _extract_function_body(cls.html, "function drawOpRig(now)")

    def test_op_rig_strict_chrome56_es5(self):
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
                re.search(pattern, self.op_iife),
                f"ES5 violation ({label}) found in Operator Rig IIFE",
            )

    def test_op_state_and_wall_clock_dt_structure(self):
        self.assertIn("lastTs:0", self.op_iife)
        self.assertIn("animT:0", self.op_iife)
        self.assertIn("domAcc:0", self.op_iife)
        self.assertIn('imgSrc:""', self.op_iife)
        self.assertIn("Math.min(0.25,Math.max(0,", self.draw_body)
        self.assertIn("0.9*dt", self.draw_body)
        self.assertIn("OP_STATE.domAcc>=0.25", self.draw_body)
        self.assertIn("var shouldLoop=(!isSleep&&(opActive||OP_STATE.alertPulse>0))", self.draw_body)
        self.assertIn("!shouldLoop||OP_STATE.domAcc>=0.25", self.draw_body)
        self.assertIn('shouldLoop&&VIEW==="hud"&&!document.hidden&&!OP_RAF', self.draw_body)
        self.assertIn('"PAUSED"', self.draw_body)
        self.assertIn('"STALE"', self.draw_body)
        self.assertIn('"SLEEP"', self.draw_body)
        self.assertIn('"#8b97ad"', self.draw_body)
        self.assertIn("OP_STATE.lastTs=0", self.draw_body)
        self.assertNotIn("OP_STATE.frame/60", self.draw_body)
        self.assertNotIn("OP_STATE.frame%15", self.draw_body)
        self.assertNotIn("-0.015", self.draw_body)

    def test_draw_op_rig_focus_label_fallback_when_drawk_active(self):
        self.assertNotIn("if(DRAWK&&DW&&DW.facts)", self.draw_body)
        self.assertIn(
            "if(DRAWK)focusLbl=String((DW&&DW.facts&&(DW.facts.ssid||DW.facts.bssid))||(DW&&DW.key)||DRAWK).toUpperCase().slice(0,18);",
            self.draw_body,
        )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestOpRigBrowser(unittest.TestCase):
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

    def _open_controlled_hud_page(self):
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
        # Intercept requestAnimationFrame so drawOpRig can be stepped with deterministic timestamps.
        page.add_init_script(
            """
            (function() {
                var origRAF = window.requestAnimationFrame.bind(window);
                window.__opRigCb = null;
                window.__opRigAuto = false;
                window.requestAnimationFrame = function(cb) {
                    if (cb && cb.name === "drawOpRig") {
                        window.__opRigCb = cb;
                        if (window.__opRigAuto) {
                            return origRAF(cb);
                        }
                        return 0;
                    }
                    return origRAF(cb);
                };
            })();
            """
        )
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(300)
        return ctx, page, errors

    def test_zero_pixel_changes_in_standby_stale_and_paused_states(self):
        ctx, page, errors = self._open_controlled_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        var canvas = document.getElementById("opCanvas");
                        var cctx = canvas.getContext("2d");
                        var W = canvas.width, H = canvas.height;

                        function diffRegion(imgA, imgB) {
                            var changed = 0;
                            for (var i = 0; i < imgA.length; i += 4) {
                                if (imgA[i] !== imgB[i] || imgA[i+1] !== imgB[i+1] ||
                                    imgA[i+2] !== imgB[i+2] || imgA[i+3] !== imgB[i+3]) {
                                    changed++;
                                }
                            }
                            return changed;
                        }

                        function runInactiveScenario(setupFn) {
                            window.VIEW = "hud";
                            window.HUD_HOVER = null;
                            window.DRAWK = null;
                            setupFn(simNow);

                            // Settle initial state & trigger at least one 0.25s DOM refresh
                            for (var k = 0; k < 20; k++) {
                                rafTs += 16.6667;
                                simNow += 17;
                                window.__opRigCb(rafTs);
                            }

                            var eqBefore = new Uint8ClampedArray(cctx.getImageData(10, H - 32, 70, 22).data);
                            var fullBefore = new Uint8ClampedArray(cctx.getImageData(0, 0, W, H).data);

                            // Advance 350 ms (~21 frames at 60fps)
                            var scanDraws = 0;
                            var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                                if (this.canvas === canvas && x === 0 && w === W && h === 2) {
                                    scanDraws++;
                                }
                                return origFillRect.apply(this, arguments);
                            };
                            try {
                                for (var f = 0; f < 21; f++) {
                                    rafTs += 16.6667;
                                    simNow += 17;
                                    window.__opRigCb(rafTs);
                                }
                            } finally {
                                CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                            }

                            var eqAfter = cctx.getImageData(10, H - 32, 70, 22).data;
                            var fullAfter = cctx.getImageData(0, 0, W, H).data;

                            return {
                                eqDiff: diffRegion(eqBefore, eqAfter),
                                fullDiff: diffRegion(fullBefore, fullAfter),
                                scanDraws: scanDraws,
                                opState: document.getElementById("opState").textContent
                            };
                        }

                        var standby = runInactiveScenario(function(now) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = now;
                            window.HUD_CONS = [];
                        });

                        var paused = runInactiveScenario(function(now) {
                            window.TM.on = true;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = now;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 },
                                { skey: "w:2", id: "AP2", type: "WIFI BSS", mhz: 5180, sig: -60 }
                            ];
                        });

                        var staleCached = runInactiveScenario(function(now) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = true;
                            window.lastMsg = now;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                            ];
                        });

                        var staleDisconnected = runInactiveScenario(function() {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = 0;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                            ];
                        });

                        var staleOld = runInactiveScenario(function(now) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = now - 25000;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                            ];
                        });

                        return {
                            standby: standby,
                            paused: paused,
                            staleCached: staleCached,
                            staleDisconnected: staleDisconnected,
                            staleOld: staleOld
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            for key, expected_label in (
                ("standby", "STANDBY"),
                ("paused", "PAUSED"),
                ("staleCached", "STALE"),
                ("staleDisconnected", "STALE"),
                ("staleOld", "STALE"),
            ):
                with self.subTest(state=key):
                    st = res[key]
                    self.assertEqual(st["eqDiff"], 0, f"{key}: equalizer pixels changed: {st}")
                    self.assertEqual(st["fullDiff"], 0, f"{key}: canvas pixels changed: {st}")
                    self.assertEqual(st["scanDraws"], 0, f"{key}: scanline was drawn: {st}")
                    self.assertEqual(st["opState"], expected_label, f"{key}: wrong #opState: {st}")
        finally:
            ctx.close()

    def test_active_motion_for_live_and_replay_telemetry(self):
        ctx, page, errors = self._open_controlled_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        var canvas = document.getElementById("opCanvas");
                        var cctx = canvas.getContext("2d");
                        var W = canvas.width, H = canvas.height;

                        function diffRegion(imgA, imgB) {
                            var changed = 0;
                            for (var i = 0; i < imgA.length; i += 4) {
                                if (imgA[i] !== imgB[i] || imgA[i+1] !== imgB[i+1] ||
                                    imgA[i+2] !== imgB[i+2] || imgA[i+3] !== imgB[i+3]) {
                                    changed++;
                                }
                            }
                            return changed;
                        }

                        function runActive(setupFn) {
                            window.VIEW = "hud";
                            window.HUD_HOVER = null;
                            window.DRAWK = null;
                            setupFn(simNow);

                            // Prime one frame
                            rafTs += 16.6667;
                            window.__opRigCb(rafTs);
                            var eqBefore = new Uint8ClampedArray(cctx.getImageData(10, H - 32, 70, 22).data);

                            var scanYs = [];
                            var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                                if (this.canvas === canvas && x === 0 && w === W && h === 2) {
                                    scanYs.push(y);
                                }
                                return origFillRect.apply(this, arguments);
                            };
                            try {
                                for (var f = 0; f < 20; f++) {
                                    rafTs += 16.6667;
                                    simNow += 17;
                                    if (!window.TM.on) window.lastMsg = simNow;
                                    window.__opRigCb(rafTs);
                                }
                            } finally {
                                CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                            }

                            var eqAfter = cctx.getImageData(10, H - 32, 70, 22).data;
                            return {
                                eqDiff: diffRegion(eqBefore, eqAfter),
                                scanCount: scanYs.length,
                                scanFirst: scanYs[0],
                                scanLast: scanYs[scanYs.length - 1],
                                opState: document.getElementById("opState").textContent
                            };
                        }

                        var live = runActive(function(now) {
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = now;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -45 },
                                { skey: "w:2", id: "AP2", type: "WIFI BSS", mhz: 5180, sig: -62 }
                            ];
                        });

                        var replay = runActive(function() {
                            window.TM.on = true;
                            window.TM.play = true;
                            window.IS_CACHED = false;
                            window.lastMsg = 0; // Replay stays active even if live socket is idle
                            window.HUD_CONS = [
                                { skey: "w:1", id: "REPLAY_AP", type: "WIFI BSS", mhz: 2437, sig: -50 }
                            ];
                        });

                        return { live: live, replay: replay };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertGreater(res["live"]["eqDiff"], 0)
            self.assertEqual(res["live"]["scanCount"], 20)
            self.assertGreater(res["live"]["scanLast"], res["live"]["scanFirst"])
            self.assertEqual(res["live"]["opState"], "TRACKING 2")

            self.assertGreater(res["replay"]["eqDiff"], 0)
            self.assertEqual(res["replay"]["scanCount"], 20)
            self.assertNotEqual(res["replay"]["scanLast"], res["replay"]["scanFirst"])
            self.assertEqual(res["replay"]["opState"], "TRACKING 1")
        finally:
            ctx.close()

    def test_consistent_scanline_displacement_and_alert_decay_across_30_60_120_fps(self):
        results = {}
        for fps in (30, 60, 120):
            ctx, page, errors = self._open_controlled_hud_page()
            try:
                res = page.evaluate(
                    """(fps) => {
                        var origDateNow = Date.now;
                        var simNow = 1766000000000;
                        Date.now = function() { return simNow; };
                        try {
                            var canvas = document.getElementById("opCanvas");
                            var W = canvas.width;
                            window.VIEW = "hud";
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = simNow;
                            window.HUD_HOVER = null;
                            window.DRAWK = null;
                            window.HUD_CONS = [
                                { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                            ];

                            var stepMs = 1000 / fps;
                            var rafTs = 1000;
                            // Prime lastTs so subsequent frames have clean dt = stepMs / 1000
                            window.__opRigCb(rafTs);

                            // Measure scanline displacement over exactly 1.0 second
                            var scanYs = [];
                            var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                                if (this.canvas === canvas && x === 0 && w === W && h === 2) {
                                    scanYs.push(y);
                                }
                                return origFillRect.apply(this, arguments);
                            };
                            try {
                                for (var i = 0; i < fps; i++) {
                                    rafTs += stepMs;
                                    simNow += stepMs;
                                    window.lastMsg = simNow;
                                    window.__opRigCb(rafTs);
                                }
                            } finally {
                                CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                            }

                            var scanDisplacement = scanYs[scanYs.length - 1] - scanYs[0];

                            // Trigger anomaly pulse (1.0) and verify wall-clock decay (0.9 / sec)
                            // At 0.80s: alertPulse = 1.0 - 0.72 = 0.28 (> 0.15 => ANOMALY LOCK, magenta brackets)
                            // At 1.00s: alertPulse = 1.0 - 0.90 = 0.10 (<= 0.15 => cyan brackets)
                            // By 1.05s: 0.25s DOM accumulator has fired => #opState clears to TRACKING 1
                            window._opPulse(1.0);
                            var lastBracketColor = "";
                            var origStroke = CanvasRenderingContext2D.prototype.stroke;
                            CanvasRenderingContext2D.prototype.stroke = function() {
                                if (this.canvas === canvas && this.lineWidth === 1.5) {
                                    lastBracketColor = String(this.strokeStyle).toLowerCase();
                                }
                                return origStroke.apply(this, arguments);
                            };
                            var bracketAt800ms = "";
                            var stateAt800ms = "";
                            var bracketAt1000ms = "";
                            var stateAt1050ms = "";
                            try {
                                var steps80 = Math.round(fps * 0.8);
                                for (var j = 0; j < steps80; j++) {
                                    rafTs += stepMs;
                                    simNow += stepMs;
                                    window.lastMsg = simNow;
                                    window.__opRigCb(rafTs);
                                }
                                bracketAt800ms = lastBracketColor;
                                stateAt800ms = document.getElementById("opState").textContent;

                                var steps100 = fps - steps80;
                                for (var m = 0; m < steps100; m++) {
                                    rafTs += stepMs;
                                    simNow += stepMs;
                                    window.lastMsg = simNow;
                                    window.__opRigCb(rafTs);
                                }
                                bracketAt1000ms = lastBracketColor;

                                var steps105 = Math.max(1, Math.ceil(fps * 0.05));
                                for (var n = 0; n < steps105; n++) {
                                    rafTs += stepMs;
                                    simNow += stepMs;
                                    window.lastMsg = simNow;
                                    window.__opRigCb(rafTs);
                                }
                                stateAt1050ms = document.getElementById("opState").textContent;
                            } finally {
                                CanvasRenderingContext2D.prototype.stroke = origStroke;
                            }

                            return {
                                scanFirst: scanYs[0],
                                scanLast: scanYs[scanYs.length - 1],
                                scanDisplacement: scanDisplacement,
                                bracketAt800ms: bracketAt800ms,
                                stateAt800ms: stateAt800ms,
                                bracketAt1000ms: bracketAt1000ms,
                                stateAt1050ms: stateAt1050ms
                            };
                        } finally {
                            Date.now = origDateNow;
                        }
                    }""",
                    fps,
                )
                self.assertEqual(errors, [], f"Unexpected browser errors at {fps}fps: {errors}")
                results[fps] = res
            finally:
                ctx.close()

        # Over 1.0s at 38 px/s, scanline displacement should be ~38 px (within 2 px for first-step offset/floor)
        for fps, res in results.items():
            self.assertGreaterEqual(res["scanDisplacement"], 35, f"{fps}fps displacement too low: {res}")
            self.assertLessEqual(res["scanDisplacement"], 39, f"{fps}fps displacement too high: {res}")
            self.assertEqual(res["bracketAt800ms"], "#e21b79", f"{fps}fps bracket cleared too early: {res}")
            self.assertEqual(res["stateAt800ms"], "ANOMALY LOCK", f"{fps}fps cleared too early: {res}")
            self.assertNotEqual(res["bracketAt1000ms"], "#e21b79", f"{fps}fps bracket did not clear by 1.0s: {res}")
            self.assertEqual(res["stateAt1050ms"], "TRACKING 1", f"{fps}fps DOM state did not clear by 1.05s: {res}")

        # Cross-FPS spread must be <= 2 px (previously 4x swing: 19px vs 76px)
        disps = [r["scanDisplacement"] for r in results.values()]
        self.assertLessEqual(max(disps) - min(disps), 2, f"FPS drift too large: {results}")

    def test_anomaly_lock_decays_while_paused_and_view_switch_resets_last_ts(self):
        ctx, page, errors = self._open_controlled_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        var canvas = document.getElementById("opCanvas");
                        var W = canvas.width;
                        window.VIEW = "hud";
                        window.TM.on = true;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.DRAWK = null;
                        window.HUD_CONS = [
                            { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ];

                        // Prime lastTs and pulse anomaly while PAUSED
                        window.__opRigCb(rafTs);
                        window._opPulse(1.0);
                        for (var i = 0; i < 30; i++) {
                            rafTs += 16.6667;
                            simNow += 17;
                            window.__opRigCb(rafTs);
                        }
                        var duringAnomaly = document.getElementById("opState").textContent;

                        // Advance another 0.75s (total 1.25s) while still PAUSED -> anomaly must clear to PAUSED
                        for (var j = 0; j < 45; j++) {
                            rafTs += 16.6667;
                            simNow += 17;
                            window.__opRigCb(rafTs);
                        }
                        var afterAnomaly = document.getElementById("opState").textContent;

                        // Now test VIEW !== "hud" resets lastTs so returning after 10s causes 0 jump
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simNow;
                        var scanBefore = null;
                        var scanAfterReturn = null;
                        var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas === canvas && x === 0 && w === W && h === 2) {
                                scanBefore = y;
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        rafTs += 16.6667;
                        window.__opRigCb(rafTs);
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;

                        // Leave HUD for 10 seconds
                        window.VIEW = "map";
                        rafTs += 1000;
                        window.__opRigCb(rafTs);

                        // Return to HUD 10 seconds later
                        window.VIEW = "hud";
                        rafTs += 10000;
                        simNow += 11000;
                        window.lastMsg = simNow;
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas === canvas && x === 0 && w === W && h === 2) {
                                scanAfterReturn = y;
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        window.__opRigCb(rafTs);
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;

                        return {
                            duringAnomaly: duringAnomaly,
                            afterAnomaly: afterAnomaly,
                            scanBefore: scanBefore,
                            scanAfterReturn: scanAfterReturn
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["duringAnomaly"], "ANOMALY LOCK")
            self.assertEqual(res["afterAnomaly"], "PAUSED")
            self.assertIsNotNone(res["scanBefore"])
            self.assertEqual(
                res["scanAfterReturn"],
                res["scanBefore"],
                f"Returning to HUD jumped scanline: {res}",
            )
        finally:
            ctx.close()

    def _open_live_raf_hud_page(self):
        """Open HUD with real requestAnimationFrame instrumented to count drawOpRig frames."""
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
        page.add_init_script(
            """
            (function() {
                var origRAF = window.requestAnimationFrame.bind(window);
                window.__opRigSchedules = 0;
                window.__opRigDraws = 0;
                window.__opRigStacks = [];
                window.__resetOpRigCounters = function() {
                    window.__opRigSchedules = 0;
                    window.__opRigDraws = 0;
                    window.__opRigStacks = [];
                };
                window.requestAnimationFrame = function(cb) {
                    if (cb && cb.name === "drawOpRig") {
                        window.__opRigSchedules++;
                        window.__opRigStacks.push((new Error()).stack || "");
                        return origRAF(function(ts) {
                            window.__opRigDraws++;
                            return cb(ts);
                        });
                    }
                    return origRAF(cb);
                };
                // Stub WebSocket so tests can deterministically inject heartbeat/close events.
                window.__mockWsInstances = [];
                window.WebSocket = function(url) {
                    this.url = url;
                    this.readyState = 1;
                    this.close = function() { this.readyState = 3; };
                    window.__mockWsInstances.push(this);
                };
            })();
            """
        )
        _install_api_stubs(page)
        page.route(
            "**/api/contact/**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=(
                    '{"key":"wifi:aa:bb:cc:dd:ee:01","watch":false,"note":"",'
                    '"active_days_7d":3,"hist":[[1766000000,-48]],'
                    '"facts":{"ssid":"CORP-AP-01","bssid":"aa:bb:cc:dd:ee:01",'
                    '"mhz":2437,"chan":6,"rssi":-48}}'
                ),
            ),
        )
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(300)
        page.evaluate(
            """() => {
                if (typeof _LAST_FETCH !== "undefined" && _LAST_FETCH) {
                    var now = Date.now();
                    _LAST_FETCH.hist = now;
                    _LAST_FETCH.ins = now;
                    _LAST_FETCH.est = now;
                }
                if (typeof window.fetchINS === "function") {
                    window.fetchINS = function() {};
                }
            }"""
        )
        return ctx, page, errors

    def test_idle_states_schedule_zero_followup_raf_frames(self):
        ctx, page, errors = self._open_live_raf_hud_page()
        try:
            scenarios = [
                ("STANDBY", "STANDBY", "window.TM.on=false;window.TM.play=false;window.IS_CACHED=false;window.lastMsg=Date.now();window.HUD_CONS=[];"),
                (
                    "TIME_MACHINE_PAUSED",
                    "PAUSED",
                    'window.TM.on=true;window.TM.play=false;window.IS_CACHED=false;window.lastMsg=Date.now();window.HUD_CONS=[{skey:"wifi:aa:bb:cc:dd:ee:01",id:"CORP-AP-01",type:"WIFI BSS",mhz:2437,sig:-48}];',
                ),
                (
                    "STALE_CACHED",
                    "STALE",
                    'window.TM.on=false;window.TM.play=false;window.IS_CACHED=true;window.lastMsg=Date.now();window.HUD_CONS=[{skey:"wifi:aa:bb:cc:dd:ee:01",id:"CORP-AP-01",type:"WIFI BSS",mhz:2437,sig:-48}];',
                ),
                (
                    "STALE_EXPIRED",
                    "STALE",
                    'window.TM.on=false;window.TM.play=false;window.IS_CACHED=false;window.lastMsg=Date.now()-30000;window.HUD_CONS=[{skey:"wifi:aa:bb:cc:dd:ee:01",id:"CORP-AP-01",type:"WIFI BSS",mhz:2437,sig:-48}];',
                ),
            ]
            for name, expected_label, setup_js in scenarios:
                with self.subTest(state=name):
                    page.evaluate(
                        f"""() => {{
                            window.SCENE = "patrol";
                            window.VIEW = "hud";
                            window.HUD_HOVER = null;
                            window.DRAWK = null;
                            {setup_js}
                            if (typeof _sleepWasStale !== "undefined") {{
                                _sleepWasStale = !!(window.IS_CACHED || !window.lastMsg || (Date.now() - window.lastMsg) > 20000);
                            }}
                            window.__resetOpRigCounters();
                            window._opSchedule();
                        }}"""
                    )
                    # Allow the single static frame to render
                    page.wait_for_timeout(80)
                    after_initial = page.evaluate(
                        """() => {
                            var c = document.getElementById("opCanvas");
                            var d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
                            var nonZero = 0;
                            for (var i = 3; i < d.length; i += 4) {
                                if (d[i] > 0) { nonZero++; break; }
                            }
                            return {
                                schedules: window.__opRigSchedules,
                                draws: window.__opRigDraws,
                                opState: document.getElementById("opState").textContent,
                                hasPixels: nonZero > 0
                            };
                        }"""
                    )
                    self.assertEqual(after_initial["schedules"], 1, f"{name}: expected 1 initial schedule, got {after_initial}")
                    self.assertEqual(after_initial["draws"], 1, f"{name}: expected 1 initial draw, got {after_initial}")
                    self.assertEqual(after_initial["opState"], expected_label, f"{name}: wrong #opState: {after_initial}")
                    self.assertTrue(after_initial["hasPixels"], f"{name}: canvas was blank")

                    # Observe for 350ms: zero follow-up animation frames should be scheduled
                    page.evaluate("() => window.__resetOpRigCounters()")
                    page.wait_for_timeout(350)
                    followup = page.evaluate(
                        "() => ({schedules: window.__opRigSchedules, draws: window.__opRigDraws})"
                    )
                    self.assertEqual(followup["schedules"], 0, f"{name}: leaked rAF schedules while idle: {followup}")
                    self.assertEqual(followup["draws"], 0, f"{name}: leaked rAF draws while idle: {followup}")

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_wakeups_on_telemetry_replay_pulse_drawer_hover_and_heartbeat(self):
        ctx, page, errors = self._open_live_raf_hud_page()
        try:
            # 1. Start in idle STANDBY and confirm 0 follow-up frames
            page.evaluate(
                """() => {
                    window.SCENE = "patrol";
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_HOVER = null;
                    window.DRAWK = null;
                    window.HUD_CONS = [];
                    window._opSchedule();
                }"""
            )
            page.wait_for_timeout(80)
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.__opRigSchedules"), 0)

            # 2. Live telemetry arrival wakes drawOpRig and starts continuous animation
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.M = {
                        state: {},
                        watchdog: {alerts: []},
                        wifi: [{bssid: "aa:bb:cc:dd:ee:01", ssid: "CORP-AP-01", mhz: 2437, rssi: -48, chan: 6, cipher: "WPA2"}],
                        ring: [],
                        phy: {last_rssi: -48, vals: [-48]}
                    };
                    window.render();
                }"""
            )
            page.wait_for_timeout(320)
            live_res = page.evaluate(
                """() => ({
                    draws: window.__opRigDraws,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertGreaterEqual(live_res["draws"], 5, f"Live telemetry did not resume rAF loop: {live_res}")
            self.assertEqual(live_res["opState"], "TRACKING 1")

            # 3. Clicking #tmpb to pause Time Machine draws PAUSED and stops rAF;
            #    clicking #tmpb to play wakes drawOpRig immediately (< 120ms, before 250ms tmSet tick)
            page.evaluate(
                """() => {
                    var nowS = Math.floor(Date.now() / 1000);
                    window.HISTS = window.HISTS || {};
                    window.HISTS["w:aa:bb:cc:dd:ee:01"] = [
                        [nowS - 900, -50],
                        [nowS - 600, -48],
                        [nowS - 300, -47],
                        [nowS, -48]
                    ];
                    window.TM.on = true;
                    window.TM.play = true;
                    window.TM.t = nowS - 600;
                    document.getElementById("tmpb").click();
                }"""
            )
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("() => document.getElementById('opState').textContent"), "PAUSED")
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__opRigSchedules"), 0, "Paused Time Machine kept scheduling rAF")

            # Click #tmpb to resume replay -> must wake immediately before 250ms interval tick
            page.evaluate("() => document.getElementById('tmpb').click()")
            page.wait_for_timeout(120)
            resume_draws = page.evaluate("() => window.__opRigDraws")
            self.assertGreaterEqual(resume_draws, 2, f"Clicking #tmpb to play did not wake immediately: {resume_draws}")

            # Pause again via #tmpb and settle
            page.evaluate("() => document.getElementById('tmpb').click()")
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("() => document.getElementById('opState').textContent"), "PAUSED")

            # 4. openDrawer in static state updates #opFocus without starting continuous rAF
            page.evaluate("() => window.__resetOpRigCounters()")
            page.evaluate("() => window.openDrawer('wifi:aa:bb:cc:dd:ee:01')")
            page.wait_for_function(
                "() => document.getElementById('opFocus').textContent === 'CORP-AP-01'",
                timeout=3000,
            )
            page.wait_for_timeout(80)
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__opRigSchedules"), 0, "openDrawer started continuous rAF in static state")

            # closeDrawer restores WIDEBAND SCAN without starting continuous rAF
            page.evaluate("() => window.closeDrawer()")
            page.wait_for_function(
                "() => document.getElementById('opFocus').textContent === 'WIDEBAND SCAN'",
                timeout=3000,
            )
            page.wait_for_timeout(80)
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(200)
            self.assertEqual(
                page.evaluate("() => window.__opRigSchedules"),
                0,
                f"closeDrawer started continuous rAF in static state: {page.evaluate('() => window.__opRigStacks')}",
            )

            # 5. Hovering a carrier row in #cb while static updates #opFocus without continuous rAF
            page.evaluate(
                """() => {
                    var row = document.querySelector('#cb [data-k]');
                    if (row) {
                        row.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
                    }
                }"""
            )
            page.wait_for_function(
                "() => document.getElementById('opFocus').textContent === 'CORP-AP-01'",
                timeout=3000,
            )
            page.wait_for_timeout(80)
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__opRigSchedules"), 0, "Hover started continuous rAF in static state")
            page.evaluate(
                "() => document.getElementById('cb').dispatchEvent(new MouseEvent('mouseleave'))"
            )
            page.wait_for_function(
                "() => document.getElementById('opFocus').textContent === 'WIDEBAND SCAN'",
                timeout=3000,
            )

            # 6. window._opPulse(1.0) while paused animates ANOMALY LOCK, decays to PAUSED, then stops
            page.evaluate("() => { window.__resetOpRigCounters(); window._opPulse(1.0); }")
            page.wait_for_function(
                "() => document.getElementById('opState').textContent === 'ANOMALY LOCK'",
                timeout=2000,
            )
            page.wait_for_function(
                "() => document.getElementById('opState').textContent === 'PAUSED'",
                timeout=3000,
            )
            # #opState switches to PAUSED once alertPulse <= 0.15, which still needs
            # up to 0.15 / 0.9 ~= 167ms (+ frame jitter) to finish decaying to 0.
            page.wait_for_timeout(250)
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(250)
            self.assertEqual(
                page.evaluate("() => window.__opRigSchedules"),
                0,
                "drawOpRig kept scheduling rAF after alertPulse decayed to 0",
            )

            # 7. WebSocket heartbeat wakes drawOpRig from STALE_EXPIRED and resumes active animation
            page.evaluate(
                """() => {
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now() - 30000;
                    if (typeof _sleepWasStale !== "undefined") _sleepWasStale = true;
                    window._opSchedule();
                }"""
            )
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("() => document.getElementById('opState').textContent"), "STALE")
            page.evaluate("() => window.__resetOpRigCounters()")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.__opRigSchedules"), 0)

            page.evaluate(
                """() => {
                    var sock = window.__mockWsInstances[window.__mockWsInstances.length - 1];
                    if (sock && typeof sock.onmessage === 'function') {
                        sock.onmessage({data: '{"hb":1}'});
                    }
                }"""
            )
            page.wait_for_timeout(320)
            hb_res = page.evaluate(
                """() => ({
                    draws: window.__opRigDraws,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertGreaterEqual(hb_res["draws"], 5, f"WebSocket heartbeat did not wake drawOpRig: {hb_res}")
            self.assertEqual(hb_res["opState"], "TRACKING 1")

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_open_op_drawer_skips_unchanged_portrait_reload_and_retries_on_error(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        portrait_reqs = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        page.on(
            "request",
            lambda req: portrait_reqs.append(req.url)
            if "/assets/operator_hud.webp" in req.url or "/assets/operator_rig.webp" in req.url
            else None,
        )
        page.add_init_script(
            """
            (function() {
                window.__opCanvasTexts = [];
                window.__opDrawImages = 0;
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt) {
                    if (this.canvas && this.canvas.id === "opCanvas") {
                        window.__opCanvasTexts.push(String(txt));
                    }
                    return origFillText.apply(this, arguments);
                };
                var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                CanvasRenderingContext2D.prototype.drawImage = function() {
                    if (this.canvas && this.canvas.id === "opCanvas") {
                        window.__opDrawImages++;
                    }
                    return origDrawImage.apply(this, arguments);
                };
            })();
            """
        )
        _install_api_stubs(page)

        ops = [
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.webp",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
            {
                "name": "VANGUARD",
                "portrait": "/assets/operator_rig.webp",
                "video": "",
                "source": "local",
            },
        ]
        state = {"active": ops[0]}

        def handle_op_api(route):
            url = route.request.url
            if "/api/operator/list" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {"active": state["active"], "items": ops, "grok_ready": False}
                    ),
                )
            elif "/api/operator/select" in url:
                payload = json.loads(route.request.post_data or "{}")
                for op in ops:
                    if op["portrait"] == payload.get("portrait"):
                        state["active"] = op
                        break
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "active": state["active"]}),
                )
            else:
                route.fallback()

        page.route("**/api/operator/**", handle_op_api)
        try:
            page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
            page.wait_for_selector("#enterB", timeout=5000)
            page.evaluate("() => { var b = document.getElementById('bootz'); if (b && b.parentNode) b.parentNode.removeChild(b); }")
            page.wait_for_function("() => window.__opDrawImages > 0", timeout=5000)
            page.wait_for_timeout(150)

            # Confirm initial portrait load completed.
            initial_cache_busted = [u for u in portrait_reqs if "operator_hud.webp" in u and "t=" in u]
            self.assertEqual(
                len(initial_cache_busted),
                1,
                f"Expected 1 initial cache-busted portrait fetch, got: {initial_cache_busted}",
            )

            # Reset counters, open Operator Studio (#opBtn), and confirm zero extra portrait
            # requests and zero LOADING OPERATOR... frames when portrait URL is unchanged.
            page.evaluate("() => { window.__opCanvasTexts = []; }")
            before_open_reqs = len(portrait_reqs)
            page.click("#opBtn")
            page.wait_for_function(
                "() => document.getElementById('opDrawer').style.display === 'block'",
                timeout=3000,
            )
            page.wait_for_timeout(350)

            canvas_texts = page.evaluate("() => window.__opCanvasTexts.slice()")
            cache_busted_after = [
                u for u in portrait_reqs[before_open_reqs:] if "t=" in u
            ]
            self.assertEqual(
                cache_busted_after,
                [],
                f"Opening #opBtn triggered unexpected cache-busted portrait reload(s): {cache_busted_after}",
            )
            loading_frames = [t for t in canvas_texts if "LOADING OPERATOR" in t]
            self.assertEqual(
                loading_frames,
                [],
                f"Opening #opBtn painted LOADING OPERATOR... frames: {loading_frames}",
            )

            # Switching to a different operator in #opRoster must still load the new portrait.
            before_switch_reqs = len(portrait_reqs)
            page.click('#opRoster .op-card[data-idx="1"]')
            page.wait_for_function(
                "() => document.getElementById('opTitle').textContent === 'OP · VANGUARD'",
                timeout=3000,
            )
            page.wait_for_timeout(250)
            rig_reqs = [
                u for u in portrait_reqs[before_switch_reqs:]
                if "operator_rig.webp" in u and "t=" in u
            ]
            self.assertEqual(
                len(rig_reqs),
                1,
                f"Expected 1 cache-busted fetch when switching operator, got: {rig_reqs}",
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_open_op_drawer_retries_portrait_after_load_error(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        portrait_reqs = []
        fail_portrait = {"fail": True}
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "request",
            lambda req: portrait_reqs.append(req.url)
            if "/assets/operator_hud.webp" in req.url and "t=" in req.url
            else None,
        )
        page.add_init_script(
            """
            (function() {
                window.__opCanvasTexts = [];
                window.__opDrawImages = 0;
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt) {
                    if (this.canvas && this.canvas.id === "opCanvas") {
                        window.__opCanvasTexts.push(String(txt));
                    }
                    return origFillText.apply(this, arguments);
                };
                var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                CanvasRenderingContext2D.prototype.drawImage = function() {
                    if (this.canvas && this.canvas.id === "opCanvas") {
                        window.__opDrawImages++;
                    }
                    return origDrawImage.apply(this, arguments);
                };
            })();
            """
        )
        _install_api_stubs(page)
        op = {
            "name": "RECON01",
            "portrait": "/assets/operator_hud.webp",
            "video": "/assets/operator_splash.mp4",
            "source": "local",
        }
        page.route(
            "**/api/operator/list**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"active": op, "items": [op], "grok_ready": False}),
            ),
        )

        def handle_portrait(route):
            if fail_portrait["fail"] and "t=" in route.request.url:
                route.abort()
            else:
                route.continue_()

        page.route("**/assets/operator_hud.webp**", handle_portrait)
        try:
            page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
            page.wait_for_selector("#enterB", timeout=5000)
            page.evaluate("() => { var b = document.getElementById('bootz'); if (b && b.parentNode) b.parentNode.removeChild(b); }")
            page.wait_for_function(
                "() => window.__opCanvasTexts.some(function(t){ return t.indexOf('PORTRAIT UNAVAILABLE') >= 0; })",
                timeout=5000,
            )
            self.assertEqual(len(portrait_reqs), 1)
            self.assertEqual(page.evaluate("() => window.__opDrawImages"), 0)

            # Recover portrait asset and reopen Operator Studio -> must retry and render portrait.
            fail_portrait["fail"] = False
            page.click("#opBtn")
            page.wait_for_function("() => window.__opDrawImages > 0", timeout=5000)
            self.assertEqual(
                len(portrait_reqs),
                2,
                f"Expected retry portrait fetch after imgError, got: {portrait_reqs}",
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_sleep_mode_shows_muted_sleep_status_in_op_state(self):
        ctx, page, errors = self._open_controlled_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        function stepFrames(n) {
                            for (var k = 0; k < n; k++) {
                                rafTs += 16.6667;
                                simNow += 17;
                                window.__opRigCb(rafTs);
                            }
                        }

                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.DRAWK = null;
                        window.HUD_CONS = [
                            { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 },
                            { skey: "w:2", id: "AP2", type: "WIFI BSS", mhz: 5180, sig: -60 }
                        ];

                        // Active patrol mode -> TRACKING 2 in cyan (#2dccd3)
                        window.SCENE = "patrol";
                        stepFrames(20);
                        var stEl = document.getElementById("opState");
                        var patrol = {
                            text: stEl.textContent,
                            color: getComputedStyle(stEl).color
                        };

                        // Enter SLEEP mode with fresh telemetry -> SLEEP in muted #8b97ad
                        window.SCENE = "sleep";
                        stepFrames(5);
                        var sleepFresh = {
                            text: stEl.textContent,
                            color: getComputedStyle(stEl).color
                        };

                        // SLEEP with zero contacts -> still SLEEP in muted #8b97ad
                        window.HUD_CONS = [];
                        stepFrames(5);
                        var sleepEmpty = {
                            text: stEl.textContent,
                            color: getComputedStyle(stEl).color
                        };

                        // Return to patrol with contacts -> TRACKING 2 in cyan (#2dccd3)
                        window.HUD_CONS = [
                            { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 },
                            { skey: "w:2", id: "AP2", type: "WIFI BSS", mhz: 5180, sig: -60 }
                        ];
                        window.SCENE = "patrol";
                        stepFrames(20);
                        var resumed = {
                            text: stEl.textContent,
                            color: getComputedStyle(stEl).color
                        };

                        return {
                            patrol: patrol,
                            sleepFresh: sleepFresh,
                            sleepEmpty: sleepEmpty,
                            resumed: resumed
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["patrol"]["text"], "TRACKING 2")
            self.assertEqual(res["patrol"]["color"], "rgb(45, 204, 211)")
            self.assertEqual(res["sleepFresh"]["text"], "SLEEP")
            self.assertEqual(res["sleepFresh"]["color"], "rgb(139, 151, 173)")
            self.assertEqual(res["sleepEmpty"]["text"], "SLEEP")
            self.assertEqual(res["sleepEmpty"]["color"], "rgb(139, 151, 173)")
            self.assertEqual(res["resumed"]["text"], "TRACKING 2")
            self.assertEqual(res["resumed"]["color"], "rgb(45, 204, 211)")
        finally:
            ctx.close()

    def test_drawer_focus_label_fallback_without_facts_and_close_restore(self):
        ctx, page, errors = self._open_controlled_hud_page()
        try:
            # Override /api/contact for a BLE key that returns facts: null (matching deck_server.py)
            ble_key = "b:aa:bb:cc:dd:ee:ff"

            def _handle_ble_contact(route):
                url = route.request.url
                if "key=b%3Aaa%3Abb%3Acc%3Add%3Aee%3Aff" in url or f"key={ble_key}" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "key": ble_key,
                                "facts": None,
                                "active_days_7d": 1,
                                "note": "",
                                "watch": False,
                                "series": [],
                            }
                        ),
                    )
                    return
                route.fallback()

            page.route("**/api/contact*", _handle_ble_contact)

            # Open BLE contact via real openDrawer() so DRAWK and DW (with facts: null) are populated
            page.evaluate(f"() => window.openDrawer({json.dumps(ble_key)})")
            page.wait_for_function(
                f"() => window.DRAWK === {json.dumps(ble_key)} && window.DW && window.DW.facts === null",
                timeout=3000,
            )

            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        function stepFrames(n) {
                            for (var k = 0; k < n; k++) {
                                rafTs += 16.6667;
                                simNow += 17;
                                window.__opRigCb(rafTs);
                            }
                        }

                        function readOp() {
                            return {
                                state: document.getElementById("opState").textContent,
                                focus: document.getElementById("opFocus").textContent
                            };
                        }

                        window.VIEW = "hud";
                        window.SCENE = "patrol";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.HUD_CONS = [
                            { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ];

                        // 1. BLE contact opened via openDrawer with facts: null
                        stepFrames(20);
                        var bleNullFacts = readOp();

                        // 2. DW === null while DRAWK is set -> falls back to DRAWK (18-char uppercase)
                        window.DRAWK = "lte:cell-1234567890-extra";
                        window.DW = null;
                        stepFrames(20);
                        var dwNull = readOp();

                        // 3. facts.ssid takes priority over facts.bssid and DW.key
                        window.DRAWK = "wifi:aa:bb:cc:dd:ee:01";
                        window.DW = {
                            key: "wifi:aa:bb:cc:dd:ee:01",
                            facts: { ssid: "Corp-AP-Alpha", bssid: "aa:bb:cc:dd:ee:01" }
                        };
                        stepFrames(20);
                        var ssidPriority = readOp();

                        // 4. Empty facts.ssid falls back to facts.bssid
                        window.DW = {
                            key: "wifi:aa:bb:cc:dd:ee:01",
                            facts: { ssid: "", bssid: "aa:bb:cc:dd:ee:01" }
                        };
                        stepFrames(20);
                        var bssidFallback = readOp();

                        // 5. Empty facts object falls back to DW.key (truncated to 18 uppercase chars)
                        window.DRAWK = "fallback-drawk-key";
                        window.DW = {
                            key: "ble:11:22:33:44:55:66",
                            facts: {}
                        };
                        stepFrames(20);
                        var emptyFactsKeyFallback = readOp();

                        // 6. closeDrawer() clears DRAWK/DW and restores WIDEBAND SCAN
                        window.closeDrawer();
                        stepFrames(20);
                        var afterClose = readOp();

                        return {
                            bleNullFacts: bleNullFacts,
                            dwNull: dwNull,
                            ssidPriority: ssidPriority,
                            bssidFallback: bssidFallback,
                            emptyFactsKeyFallback: emptyFactsKeyFallback,
                            afterClose: afterClose
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["bleNullFacts"], {"state": "TARGET LOCK", "focus": "B:AA:BB:CC:DD:EE:F"})
            self.assertEqual(res["dwNull"], {"state": "TARGET LOCK", "focus": "LTE:CELL-123456789"})
            self.assertEqual(res["ssidPriority"], {"state": "TARGET LOCK", "focus": "CORP-AP-ALPHA"})
            self.assertEqual(res["bssidFallback"], {"state": "TARGET LOCK", "focus": "AA:BB:CC:DD:EE:01"})
            self.assertEqual(res["emptyFactsKeyFallback"], {"state": "TARGET LOCK", "focus": "BLE:11:22:33:44:55"})
            self.assertEqual(res["afterClose"], {"state": "TRACKING 1", "focus": "WIDEBAND SCAN"})
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
