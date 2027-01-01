#!/usr/bin/env python3
"""Static ES5/CSS and Playwright E2E tests for client-side eco-FX throttling."""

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
from tests.test_terrain_and_boot_perf import _extract_function_body


class TestClientEcoFxStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_inline_scripts_pass_acorn_es5(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn not installed")
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", self.html)
        self.assertGreater(len(scripts), 0)
        for idx, script in enumerate(scripts):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script {idx} failed Chrome 56 ES5 acorn check: {proc.stderr}",
            )

    def test_eco_fx_css_and_polling_contracts(self):
        self.assertIn(
            "body.eco-fx #light.alert,body.eco-fx #bootOpImg,body.eco-fx #bootz .bootbar i.scan{animation:none}",
            self.html,
        )
        # Global estate polling must not be restricted to VIEW === "hud"
        self.assertIn("setInterval(function(){if(!document.hidden)fetchEST();},10000);if(!document.hidden)fetchEST();", self.html)
        self.assertNotIn('if(!document.hidden&&VIEW==="hud")fetchEST()', self.html)

        # Verify refreshStaleEndpoints calls fetchEST() before view branches
        m_ref = re.search(r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\n\}", self.html)
        self.assertIsNotNone(m_ref)
        ref_src = m_ref.group(0)
        self.assertLess(
            ref_src.index('if(_isStale("est",10000))fetchEST();'),
            ref_src.index('if(v==="hud")'),
        )

        # Verify updateEcoFx and gated loops contain no ES6+ syntax
        update_body = _extract_function_body(self.html, "function updateEcoFx(d,bOk)")
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        field_body = _extract_function_body(self.html, "function fieldLoop(ts)")
        op_body = _extract_function_body(self.html, "function drawOpRig(now)")
        for name, body in [
            ("updateEcoFx", update_body),
            ("hudScopeLoop", hud_body),
            ("fieldLoop", field_body),
            ("drawOpRig", op_body),
        ]:
            for pat, label in [
                (r"\blet\b", "let"),
                (r"\bconst\b", "const"),
                (r"=>", "arrow function"),
                (r"`", "template literal"),
                (r"\?\.", "optional chaining"),
                (r"\?\?", "nullish coalescing"),
                (r"Number\.isFinite", "Number.isFinite"),
            ]:
                self.assertIsNone(
                    re.search(pat, body),
                    f"Non-ES5 syntax ({label}) found in {name}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestClientEcoFxBrowser(unittest.TestCase):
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

    def _open_deck_page(self, initial_estate=None):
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

        estate_state = {
            "payload": dict(
                {
                    "ok": True,
                    "ts": 1766000600,
                    "battery_pct": 80,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 1048576,
                    "alerts_n": 0,
                    "uptime_s": 3660,
                    "mac": {"brain": "ok", "ts": 1766000300},
                },
                **(initial_estate or {}),
            ),
            "hits": 0,
        }

        _install_api_stubs(page)

        def handle_estate(route):
            estate_state["hits"] += 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(estate_state["payload"]),
            )

        page.route("**/api/estate**", handle_estate)
        page.route(
            "**/api/contact**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "key": "wifi:aa:bb:cc:dd:ee:01",
                        "watch": False,
                        "note": "",
                        "active_days_7d": 3,
                        "hist": [[1766000000, -48]],
                        "facts": {
                            "ssid": "CORP-AP-01",
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "mhz": 2437,
                            "chan": 6,
                            "rssi": -48,
                        },
                    }
                ),
            ),
        )
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(300)
        return ctx, page, estate_state, errors

    def test_global_polling_hysteresis_invalid_readings_and_eb_batt_label(self):
        ctx, page, estate_state, errors = self._open_deck_page({"battery_pct": 80, "usb_online": "1"})
        try:
            # 1. Healthy battery on HUD -> eco-FX off
            snap0 = page.evaluate(
                """() => ({
                    hasEco: document.body.classList.contains("eco-fx"),
                    ecoFx: window.ECO_FX,
                    estState: window.EST_STATE,
                    battText: document.getElementById("ebBatt").textContent
                })"""
            )
            self.assertFalse(snap0["hasEco"])
            self.assertFalse(snap0["ecoFx"])
            self.assertEqual(snap0["estState"]["battery_pct"], 80)
            self.assertEqual(snap0["estState"]["usb_online"], "1")
            self.assertEqual(snap0["battText"], "BATT 80%")

            # 2. Invalid/unavailable battery readings (<= 0, null, missing, >100, string) never lock into eco-FX
            for bad_val in [0, -1, None, 101, "18"]:
                with self.subTest(bad_battery=bad_val):
                    estate_state["payload"]["battery_pct"] = bad_val
                    with page.expect_response("**/api/estate**"):
                        page.evaluate("() => window.fetchEST()")
                    page.wait_for_timeout(30)
                    has_eco = page.evaluate("() => document.body.classList.contains('eco-fx')")
                    self.assertFalse(has_eco, f"Invalid battery_pct={bad_val!r} should not enable eco-fx")

            # Missing battery_pct key
            estate_state["payload"].pop("battery_pct", None)
            with page.expect_response("**/api/estate**"):
                page.evaluate("() => window.fetchEST()")
            page.wait_for_timeout(30)
            self.assertFalse(page.evaluate("() => document.body.classList.contains('eco-fx')"))

            # 3. Switch to Field view and verify /api/estate polling activates eco-FX at 18%
            page.evaluate("() => { window.setView('field'); window._LAST_FETCH.est = 0; }")
            estate_state["payload"]["battery_pct"] = 18
            estate_state["payload"]["usb_online"] = "0"
            hits_before = estate_state["hits"]
            with page.expect_response("**/api/estate**"):
                page.evaluate("() => window.refreshStaleEndpoints('field')")
            page.wait_for_function("() => document.body.classList.contains('eco-fx')", timeout=5000)

            self.assertGreater(estate_state["hits"], hits_before, "Expected /api/estate poll while on Field view")
            snap_low = page.evaluate(
                """() => ({
                    view: window.VIEW,
                    hasEco: document.body.classList.contains("eco-fx"),
                    ecoFx: window.ECO_FX,
                    estState: window.EST_STATE,
                    battText: document.getElementById("ebBatt").textContent,
                    battAria: document.getElementById("ebBatt").getAttribute("aria-label")
                })"""
            )
            self.assertEqual(snap_low["view"], "field")
            self.assertTrue(snap_low["hasEco"])
            self.assertTrue(snap_low["ecoFx"])
            self.assertEqual(snap_low["estState"]["battery_pct"], 18)
            self.assertEqual(snap_low["estState"]["usb_online"], "0")
            self.assertIn("BATT 18% ECO", snap_low["battText"])
            self.assertIn("BATT 18% ECO", snap_low["battAria"])

            # 4. Hysteresis: raising battery_pct to 26 keeps body.eco-fx active
            estate_state["payload"]["battery_pct"] = 26
            with page.expect_response("**/api/estate**"):
                page.evaluate("() => window.fetchEST()")
            page.wait_for_function(
                "() => document.getElementById('ebBatt').textContent.indexOf('26%') >= 0",
                timeout=5000,
            )
            snap_hyst = page.evaluate(
                """() => ({
                    hasEco: document.body.classList.contains("eco-fx"),
                    ecoFx: window.ECO_FX,
                    battText: document.getElementById("ebBatt").textContent
                })"""
            )
            self.assertTrue(snap_hyst["hasEco"])
            self.assertTrue(snap_hyst["ecoFx"])
            self.assertIn("BATT 26% ECO", snap_hyst["battText"])

            # 5. Recovery: raising battery_pct to 30 clears body.eco-fx and ECO label
            estate_state["payload"]["battery_pct"] = 30
            estate_state["payload"]["usb_online"] = "1"
            with page.expect_response("**/api/estate**"):
                page.evaluate("() => window.fetchEST()")
            page.wait_for_function("() => !document.body.classList.contains('eco-fx')", timeout=5000)
            snap_rec = page.evaluate(
                """() => ({
                    hasEco: document.body.classList.contains("eco-fx"),
                    ecoFx: window.ECO_FX,
                    battText: document.getElementById("ebBatt").textContent
                })"""
            )
            self.assertFalse(snap_rec["hasEco"])
            self.assertFalse(snap_rec["ecoFx"])
            self.assertEqual(snap_rec["battText"], "BATT 30%")
            self.assertNotIn("ECO", snap_rec["battText"])

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_css_animations_pause_under_eco_fx_and_alerts_stay_visible(self):
        ctx, page, estate_state, errors = self._open_deck_page({"battery_pct": 80})
        try:
            res = page.evaluate(
                """() => {
                    var light = document.getElementById("light");
                    light.classList.add("alert");

                    // Recreate minimal boot animation targets if ?boot=0 removed #bootz
                    var bootz = document.getElementById("bootz");
                    if (!bootz) {
                        bootz = document.createElement("div");
                        bootz.id = "bootz";
                        bootz.style.display = "block";
                        bootz.innerHTML = '<img id="bootOpImg" /><div class="bootbar"><i class="scan"></i></div>';
                        document.body.appendChild(bootz);
                    }
                    var opImg = document.getElementById("bootOpImg");
                    var scan = bootz.querySelector(".bootbar i.scan") || bootz.querySelector(".bootbar i");
                    if (scan) scan.classList.add("scan");

                    function readStyles() {
                        var ls = getComputedStyle(light);
                        return {
                            lightAnim: ls.animationName,
                            lightBg: ls.backgroundColor,
                            lightDisplay: ls.display,
                            opImgAnim: opImg ? getComputedStyle(opImg).animationName : null,
                            scanAnim: scan ? getComputedStyle(scan).animationName : null
                        };
                    }

                    document.body.classList.remove("eco-fx");
                    var normal = readStyles();

                    document.body.classList.add("eco-fx");
                    var eco = readStyles();

                    return { normal: normal, eco: eco };
                }"""
            )
            self.assertNotEqual(res["normal"]["lightAnim"], "none")
            self.assertNotEqual(res["normal"]["opImgAnim"], "none")
            self.assertNotEqual(res["normal"]["scanAnim"], "none")

            self.assertEqual(res["eco"]["lightAnim"], "none")
            self.assertEqual(res["eco"]["opImgAnim"], "none")
            self.assertEqual(res["eco"]["scanAnim"], "none")
            # Critical alert indicator remains visible with magenta color
            self.assertNotEqual(res["eco"]["lightDisplay"], "none")
            self.assertEqual(res["eco"]["lightBg"], "rgb(226, 27, 121)")

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_canvas_redraw_throttling_and_drawer_interaction_under_eco_fx(self):
        ctx, page, estate_state, errors = self._open_deck_page({"battery_pct": 80})
        try:
            # 1. Deterministic stepped 60Hz verification for hudScopeLoop, drawOpRig, and fieldLoop
            stepped = page.evaluate(
                """() => {
                    var origPerfNow = performance.now.bind(performance);
                    var origDateNow = Date.now;
                    var origRAF = window.requestAnimationFrame.bind(window);
                    var simPerf = 10000;
                    var simWall = 1766000000000;
                    var capturedOpCb = null;

                    performance.now = function() { return simPerf; };
                    Date.now = function() { return simWall; };
                    window.requestAnimationFrame = function(cb) {
                        if (cb && cb.name === "drawOpRig") capturedOpCb = cb;
                        return 999;
                    };

                    try {
                        // Setup active HUD state
                        window.SCENE = "patrol";
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simWall;
                        window.HUD_CONS = [
                            { skey: "wifi:aa:bb:cc:dd:ee:01", id: "CORP-AP-01", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ];

                        // Capture drawOpRig callback
                        window._opSchedule();

                        var opCanvas = document.getElementById("opCanvas");
                        var fieldCanvas = document.getElementById("field");
                        var opDraws = 0, fieldDraws = 0;
                        var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                        var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                        CanvasRenderingContext2D.prototype.clearRect = function() {
                            if (this.canvas === opCanvas) opDraws++;
                            return origClearRect.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.drawImage = function() {
                            if (this.canvas === fieldCanvas) fieldDraws++;
                            return origDrawImage.apply(this, arguments);
                        };

                        function measureHudAndOp(eco) {
                            window.ECO_FX = eco;
                            window.HUD_LAST_TS = 0;
                            var frmStart = window.HUD_FRM;
                            opDraws = 0;
                            // Prime first frame
                            simPerf += 16.6667; simWall += 17; window.lastMsg = simWall;
                            window.hudScopeLoop();
                            capturedOpCb(simPerf);
                            // Step 60 frames over 1000ms
                            for (var i = 0; i < 60; i++) {
                                simPerf += 16.6667; simWall += 17; window.lastMsg = simWall;
                                window.hudScopeLoop();
                                capturedOpCb(simPerf);
                            }
                            return { hudDraws: window.HUD_FRM - frmStart, opDraws: opDraws };
                        }

                        var hudNormal = measureHudAndOp(false);
                        var hudEco = measureHudAndOp(true);
                        var hudRestored = measureHudAndOp(false);

                        // Setup active Field state with a pulsing event
                        window.VIEW = "field";
                        var off = document.createElement("canvas");
                        off.width = 400; off.height = 200;
                        window.FIMG = off;
                        window.FW = 400; window.FH = 200;
                        window.F = { t0: simWall / 1000 - 3600, t1: simWall / 1000, mins: 60 };
                        window.FL = { wifi: 1, lte: 1, evt: 1, watch: 1 };
                        window.F_PULSE_EVTS = [{ x: 100, y: 100, t: simWall / 1000 - 30, rule: "EVIL_TWIN", mhz: 2437 }];
                        window.F_EVT_PTS = window.F_PULSE_EVTS;
                        window.F_WATCH_PTS = [];

                        function measureField(eco) {
                            window.ECO_FX = eco;
                            window.F_DIRTY = true;
                            window.F_LAST_TS = 0;
                            fieldDraws = 0;
                            simPerf += 16.6667; simWall += 17;
                            window.fieldLoop(simPerf);
                            for (var j = 0; j < 60; j++) {
                                simPerf += 16.6667; simWall += 17;
                                window.fieldLoop(simPerf);
                            }
                            return fieldDraws;
                        }

                        var fieldNormal = measureField(false);
                        var fieldEco = measureField(true);

                        CanvasRenderingContext2D.prototype.clearRect = origClearRect;
                        CanvasRenderingContext2D.prototype.drawImage = origDrawImage;
                        return {
                            hudNormal: hudNormal,
                            hudEco: hudEco,
                            hudRestored: hudRestored,
                            fieldNormal: fieldNormal,
                            fieldEco: fieldEco
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                        window.requestAnimationFrame = origRAF;
                        window.ECO_FX = false;
                        window.VIEW = "hud";
                    }
                }"""
            )

            # Normal mode: ~61 draws over 1s (prime + 60 frames)
            self.assertGreaterEqual(stepped["hudNormal"]["hudDraws"], 55)
            self.assertGreaterEqual(stepped["hudNormal"]["opDraws"], 55)

            # Eco-FX mode: <= 12 draws per second (100ms minimum interval -> ~11 draws)
            self.assertLessEqual(stepped["hudEco"]["hudDraws"], 12)
            self.assertGreaterEqual(stepped["hudEco"]["hudDraws"], 8)
            self.assertLessEqual(stepped["hudEco"]["opDraws"], 12)
            self.assertGreaterEqual(stepped["hudEco"]["opDraws"], 8)
            self.assertLessEqual(stepped["fieldEco"], 12)
            self.assertGreaterEqual(stepped["fieldEco"], 8)
            self.assertLess(stepped["fieldEco"], stepped["fieldNormal"])

            # Restored after exiting eco-FX: back to full rate
            self.assertGreaterEqual(stepped["hudRestored"]["hudDraws"], 55)
            self.assertGreaterEqual(stepped["hudRestored"]["opDraws"], 55)

            # 2. Verify drawer interaction still works while body.eco-fx is active
            estate_state["payload"]["battery_pct"] = 18
            page.evaluate("() => { window.setView('hud'); window.fetchEST(); }")
            page.wait_for_timeout(150)
            self.assertTrue(page.evaluate("() => document.body.classList.contains('eco-fx')"))

            page.evaluate("() => window.openDrawer('wifi:aa:bb:cc:dd:ee:01')")
            page.wait_for_timeout(200)
            drawer_open = page.evaluate(
                """() => {
                    var dr = document.getElementById("drawer");
                    return !!(dr && dr.style.display === "block" && window.DRAWK === "wifi:aa:bb:cc:dd:ee:01");
                }"""
            )
            self.assertTrue(drawer_open, "Contact drawer must remain interactive under body.eco-fx")

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
