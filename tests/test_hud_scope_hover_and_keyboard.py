"""Regression tests for HUD scope watched hover reticle, waterfall crosshair, and keyboard focus/navigation."""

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

from tests.test_hud_scope_callout_stacking import _extract_function_body, _run_node
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestHudScopeHoverAndKeyboardStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        hit_start = cls.html.index('(function(){var sc=$("hudScopeC");')
        hit_end = cls.html.index("function chirp(", hit_start)
        cls.interaction_block = cls.html[hit_start:hit_end]

    def test_strict_chrome56_es5_compliance(self):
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
        for name, src in (
            ("hudScopeLoop", self.hud_body),
            ("hudScopeC interaction block", self.interaction_block),
        ):
            for pat, desc in forbidden:
                self.assertIsNone(
                    re.search(pat, src),
                    f"Found non-ES5 syntax ({desc}) in {name}",
                )

        res = _run_node(
            "new Function("
            + json.dumps(
                "function hudScopeLoop()"
                + self.hud_body
                + "\n"
                + self.interaction_block
            )
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input="function hudScopeLoop()" + self.hud_body + "\n" + self.interaction_block,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed:\n{proc.stderr}",
            )

    def test_scope_canvas_focus_attributes_and_css(self):
        m = re.search(r'<canvas\s+id="hudScopeC"[^>]*>', self.html)
        self.assertIsNotNone(m, "Expected #hudScopeC canvas element")
        tag = m.group(0)
        self.assertIn('tabindex="0"', tag)
        self.assertIn('role="application"', tag)
        self.assertIn("aria-label=", tag)

        self.assertIn("#hudScopeC:focus", self.html)
        self.assertNotIn("#hudScopeC:focus-visible", self.html)

    def test_waterfall_hover_overlay_includes_watched_peaks(self):
        self.assertIn("if(!p5.hovered)continue;", self.hud_body)
        self.assertNotIn("if(!p5.hovered||p5.watched)continue;", self.hud_body)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeHoverAndKeyboardBrowser(unittest.TestCase):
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

    def _open_hud_page(self, viewport=None):
        ctx = self.browser.new_context(
            viewport=viewport or {"width": 1280, "height": 800}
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

    def test_watched_peak_hover_reticle_and_waterfall_crosshair(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var orig = {
                        arc: sctx.arc,
                        strokeRect: sctx.strokeRect,
                        stroke: sctx.stroke,
                        beginPath: sctx.beginPath,
                        moveTo: sctx.moveTo,
                        lineTo: sctx.lineTo,
                        setLineDash: sctx.setLineDash
                    };

                    try {
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.WATCH = { "w:aa:bb:cc:dd:ee:01": 1 };
                        window.HUD_HOVER = null;
                        window.HISTS = {};
                        window.M = {
                            ts: simNow / 1000,
                            state: { lte_cells: [] },
                            watchdog: { alerts: [] },
                            wifi: [
                                { bssid: "aa:bb:cc:dd:ee:01", ssid: "WATCH_TARGET", mhz: 2437, chan: 6, rssi: -40, first: simNow / 1000 - 60, last: simNow / 1000 },
                                { bssid: "aa:bb:cc:dd:ee:02", ssid: "OTHER_AP", mhz: 5180, chan: 36, rssi: -55, first: simNow / 1000 - 60, last: simNow / 1000 }
                            ],
                            cells: []
                        };
                        window.render();

                        // Paint persistent watched rails into HUD_WF
                        window.hudScopeLoop();
                        var wfLogH = window.HUD_WF._logH || window.HUD_WF.height;
                        var wfStepMs = Math.ceil(10000 / wfLogH);
                        window.HUD_WF_TS = simNow;
                        for (var k = 0; k < 4; k++) {
                            simNow += wfStepMs;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }

                        var targetPeak = null;
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:dd:ee:01") {
                                targetPeak = window.HUD_PEAKS[i];
                                break;
                            }
                        }

                        function traceHoverState(hoverKey) {
                            var rings = [];
                            var cyanBorders = [];
                            var wfCrosshairs = [];
                            var curPath = [];
                            var curDash = [];

                            window.HUD_HOVER = hoverKey;
                            sctx.beginPath = function() {
                                curPath = [];
                                return orig.beginPath.apply(this, arguments);
                            };
                            sctx.moveTo = function(x, y) {
                                curPath.push([x, y]);
                                return orig.moveTo.apply(this, arguments);
                            };
                            sctx.lineTo = function(x, y) {
                                curPath.push([x, y]);
                                return orig.lineTo.apply(this, arguments);
                            };
                            sctx.setLineDash = function(d) {
                                curDash = Array.prototype.slice.call(d || []);
                                return orig.setLineDash.apply(this, arguments);
                            };
                            sctx.arc = function(x, y, r) {
                                curPath.push(["arc", x, y, r]);
                                return orig.arc.apply(this, arguments);
                            };
                            sctx.strokeRect = function(x, y, w, h) {
                                var st = String(this.strokeStyle).toLowerCase();
                                if (st === "#2dccd3" && w >= 100 && h === 34) {
                                    cyanBorders.push({ x: x, y: y, w: w, h: h, lw: this.lineWidth });
                                }
                                return orig.strokeRect.apply(this, arguments);
                            };
                            sctx.stroke = function() {
                                var st = String(this.strokeStyle).toLowerCase();
                                if (curPath.length === 1 && curPath[0][0] === "arc" && st === "#2dccd3") {
                                    rings.push({ x: curPath[0][1], y: curPath[0][2], r: curPath[0][3] });
                                }
                                if (
                                    st === "#2dccd3" &&
                                    curPath.length === 2 &&
                                    curPath[0][1] >= window.HUD_SCOPE_PLOT.SH &&
                                    curPath[1][1] >= window.HUD_SCOPE_PLOT.H - 1
                                ) {
                                    wfCrosshairs.push({
                                        x: curPath[0][0],
                                        y0: curPath[0][1],
                                        y1: curPath[1][1],
                                        dash: curDash.slice()
                                    });
                                }
                                return orig.stroke.apply(this, arguments);
                            };

                            try {
                                window.hudScopeLoop();
                            } finally {
                                sctx.arc = orig.arc;
                                sctx.strokeRect = orig.strokeRect;
                                sctx.stroke = orig.stroke;
                                sctx.beginPath = orig.beginPath;
                                sctx.moveTo = orig.moveTo;
                                sctx.lineTo = orig.lineTo;
                                sctx.setLineDash = orig.setLineDash;
                            }

                            var sdpr = (typeof sc._dpr === "number" && sc._dpr > 0) ? sc._dpr : 1;
                            var probeX = Math.round(targetPeak.x * sdpr);
                            var probeY = Math.round((window.HUD_SCOPE_PLOT.SH + 2 + Math.floor(wfLogH / 2)) * sdpr);
                            var wfPx = sctx.getImageData(probeX, probeY, 1, 1).data;

                            var wfDpr = (typeof window.HUD_WF._dpr === "number" && window.HUD_WF._dpr > 0) ? window.HUD_WF._dpr : 1;
                            var wctx = window.HUD_WF.getContext("2d");
                            var bufCenterPx = wctx.getImageData(Math.round(targetPeak.x * wfDpr), 0, 1, 1).data;

                            return {
                                rings: rings,
                                cyanBorders: cyanBorders,
                                wfCrosshairs: wfCrosshairs,
                                mainWfPx: [wfPx[0], wfPx[1], wfPx[2]],
                                bufCenterPx: [bufCenterPx[0], bufCenterPx[1], bufCenterPx[2]]
                            };
                        }

                        var unhovered = traceHoverState(null);
                        var hovered = traceHoverState("w:aa:bb:cc:dd:ee:01");
                        var cleared = traceHoverState(null);

                        return {
                            unhovered: unhovered,
                            hovered: hovered,
                            cleared: cleared
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            # Unhovered watched peak: no hover ring, no outer cyan border, no waterfall hover crosshair
            self.assertEqual(len(res["unhovered"]["rings"]), 0)
            self.assertEqual(len(res["unhovered"]["cyanBorders"]), 0)
            self.assertEqual(len(res["unhovered"]["wfCrosshairs"]), 0)

            # Hovered watched peak: crisp outer cyan ring, cyan callout border, and cyan dashed waterfall crosshair
            self.assertEqual(len(res["hovered"]["rings"]), 1)
            self.assertEqual(res["hovered"]["rings"][0]["r"], 9)
            self.assertEqual(len(res["hovered"]["cyanBorders"]), 1)
            self.assertEqual(res["hovered"]["cyanBorders"][0]["lw"], 2)
            self.assertEqual(len(res["hovered"]["wfCrosshairs"]), 1)
            self.assertEqual(res["hovered"]["wfCrosshairs"][0]["dash"], [5, 3])

            # Main canvas waterfall center pixel changes from dark to cyan-tinted when hovered
            self.assertEqual(res["unhovered"]["mainWfPx"], [0, 0, 0])
            self.assertGreater(res["hovered"]["mainWfPx"][1], 30)
            self.assertGreater(res["hovered"]["mainWfPx"][2], 30)

            # Persistent HUD_WF buffer center gap remains pure black (never modified by hover overlay)
            self.assertEqual(res["hovered"]["bufCenterPx"], [0, 0, 0])

            # Clearing hover restores clean state
            self.assertEqual(len(res["cleared"]["rings"]), 0)
            self.assertEqual(len(res["cleared"]["wfCrosshairs"]), 0)
            self.assertEqual(res["cleared"]["mainWfPx"], [0, 0, 0])
        finally:
            ctx.close()

    def test_scope_focus_semantics_and_keyboard_navigation(self):
        ctx, page, errors = self._open_hud_page()
        try:
            # Seed 3 emitters with frequency order != RSSI order so x-ordering is explicitly verified
            setup = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.WATCH = { "w:aa:00:00:00:00:02": 1 };
                    window.HUD_HOVER = null;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:00:00:00:00:03", ssid: "HIGH_5G", mhz: 5745, chan: 149, rssi: -35, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:00:00:00:00:01", ssid: "LOW_24G", mhz: 2412, chan: 1, rssi: -68, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:00:00:00:00:02", ssid: "MID_24G", mhz: 2462, chan: 11, rssi: -52, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    sc.focus();
                    var cs = window.getComputedStyle(sc);
                    return {
                        activeId: document.activeElement ? document.activeElement.id : null,
                        tabindex: sc.getAttribute("tabindex"),
                        role: sc.getAttribute("role"),
                        ariaLabel: sc.getAttribute("aria-label"),
                        outlineStyle: cs.outlineStyle,
                        outlineWidth: cs.outlineWidth,
                        outlineColor: cs.outlineColor,
                        outlineOffset: cs.outlineOffset,
                        peaksBySig: window.HUD_PEAKS.map(function(p) { return p.c.skey; }),
                        peaksByX: window.HUD_PEAKS.slice().sort(function(a, b) { return a.x - b.x; }).map(function(p) { return p.c.skey; })
                    };
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(setup["activeId"], "hudScopeC")
            self.assertEqual(setup["tabindex"], "0")
            self.assertEqual(setup["role"], "application")
            self.assertTrue(setup["ariaLabel"])
            self.assertEqual(setup["outlineStyle"], "solid")
            self.assertEqual(setup["outlineWidth"], "2px")
            self.assertEqual(setup["outlineColor"], "rgb(45, 204, 211)")
            self.assertEqual(setup["outlineOffset"], "-2px")

            expected_x_order = [
                "w:aa:00:00:00:00:01",
                "w:aa:00:00:00:00:02",
                "w:aa:00:00:00:00:03",
            ]
            self.assertEqual(setup["peaksByX"], expected_x_order)
            self.assertEqual(
                setup["peaksBySig"],
                [
                    "w:aa:00:00:00:00:03",
                    "w:aa:00:00:00:00:02",
                    "w:aa:00:00:00:00:01",
                ],
            )

            def read_hover_and_hi():
                return page.evaluate(
                    """() => {
                        var hi = [];
                        var rows = document.querySelectorAll("#cb .row.hi");
                        for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                        return {
                            hover: window.HUD_HOVER,
                            hi: hi,
                            peaksBySig: window.HUD_PEAKS.map(function(p) { return p.c.skey; })
                        };
                    }"""
                )

            # ArrowRight steps in x-order and wraps around
            for expected_key in (
                expected_x_order[0],
                expected_x_order[1],
                expected_x_order[2],
                expected_x_order[0],
            ):
                page.keyboard.press("ArrowRight")
                st = read_hover_and_hi()
                self.assertEqual(st["hover"], expected_key)
                self.assertEqual(st["hi"], [expected_key])
                # HUD_PEAKS descending sig order must never be mutated
                self.assertEqual(st["peaksBySig"], setup["peaksBySig"])

            # ArrowLeft wraps backward from first to last, then steps left
            page.keyboard.press("ArrowLeft")
            st = read_hover_and_hi()
            self.assertEqual(st["hover"], expected_x_order[2])
            self.assertEqual(st["hi"], [expected_x_order[2]])

            page.keyboard.press("ArrowLeft")
            st = read_hover_and_hi()
            self.assertEqual(st["hover"], expected_x_order[1])
            self.assertEqual(st["hi"], [expected_x_order[1]])

            # Enter opens Contact Drawer for active HUD_HOVER
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)
            drawer_state = page.evaluate(
                """() => ({
                    display: window.getComputedStyle(document.getElementById("drawer")).display,
                    drawk: window.DRAWK
                })"""
            )
            self.assertNotEqual(drawer_state["display"], "none")
            self.assertEqual(drawer_state["drawk"], expected_x_order[1])

            # Re-focus scope with drawer open and HUD_HOVER set:
            # 1st Escape clears HUD_HOVER and stops propagation (drawer stays open)
            # 2nd Escape bubbles to document handler (drawer closes)
            page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    sc.focus();
                    window.HUD_HOVER = "w:aa:00:00:00:00:02";
                }"""
            )
            page.keyboard.press("Escape")
            after_esc1 = page.evaluate(
                """() => ({
                    hover: window.HUD_HOVER,
                    hiCount: document.querySelectorAll("#cb .row.hi").length,
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                })"""
            )
            self.assertIsNone(after_esc1["hover"])
            self.assertEqual(after_esc1["hiCount"], 0)
            self.assertNotEqual(after_esc1["drawerDisplay"], "none")

            page.keyboard.press("Escape")
            after_esc2 = page.evaluate(
                """() => ({
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                })"""
            )
            self.assertEqual(after_esc2["drawerDisplay"], "none")

            # Edge case: removed HUD_HOVER target during live refresh falls back to first (Right) or last (Left)
            page.evaluate(
                """() => {
                    document.getElementById("hudScopeC").focus();
                    window.HUD_HOVER = "w:gone:from:peaks";
                }"""
            )
            page.keyboard.press("ArrowRight")
            self.assertEqual(read_hover_and_hi()["hover"], expected_x_order[0])

            page.evaluate('() => { window.HUD_HOVER = "w:gone:from:peaks"; }')
            page.keyboard.press("ArrowLeft")
            self.assertEqual(read_hover_and_hi()["hover"], expected_x_order[2])

            # Blur clears HUD_HOVER and #cb .row.hi
            page.evaluate('() => { document.getElementById("hudScopeC").blur(); }')
            after_blur = read_hover_and_hi()
            self.assertIsNone(after_blur["hover"])
            self.assertEqual(after_blur["hi"], [])

            # Edge case: empty HUD_PEAKS does not throw and clears stale HUD_HOVER
            page.evaluate(
                """() => {
                    window.HUD_CONS = [];
                    window.HUD_PEAKS = [];
                    window.HUD_HOVER = "w:stale";
                    document.getElementById("hudScopeC").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")
            page.keyboard.press("ArrowLeft")
            page.keyboard.press("Enter")
            self.assertIsNone(page.evaluate("() => window.HUD_HOVER"))
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
