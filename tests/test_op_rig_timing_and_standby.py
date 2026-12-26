"""Regression tests for Operator Rig wall-clock dt timing and inactive state gating."""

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
        self.assertIn("Math.min(0.25,Math.max(0,", self.draw_body)
        self.assertIn("0.9*dt", self.draw_body)
        self.assertIn("OP_STATE.domAcc>=0.25", self.draw_body)
        self.assertIn('"PAUSED"', self.draw_body)
        self.assertIn('"STALE"', self.draw_body)
        self.assertIn("OP_STATE.lastTs=0", self.draw_body)
        self.assertNotIn("OP_STATE.frame/60", self.draw_body)
        self.assertNotIn("OP_STATE.frame%15", self.draw_body)
        self.assertNotIn("-0.015", self.draw_body)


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


if __name__ == "__main__":
    unittest.main()
