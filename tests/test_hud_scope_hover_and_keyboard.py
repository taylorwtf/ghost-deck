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
        cls.update_hud_body = _extract_function_body(cls.html, "function updateHudScope(cons)")
        cls.set_view_body = _extract_function_body(cls.html, "function setView(v)")
        cls.draw_op_body = _extract_function_body(cls.html, "function drawOpRig(now)")
        cls.plottable_body = _extract_function_body(cls.html, "function hudIsPlottableContact(c)")
        cls.has_contact_body = _extract_function_body(cls.html, "function hudHasContact(k)")
        cls.clear_hover_body = _extract_function_body(cls.html, "function clearHudHover(resetPill)")
        cls.prune_hover_body = _extract_function_body(cls.html, "function pruneHudHover()")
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
            ("updateHudScope", self.update_hud_body),
            ("setView", self.set_view_body),
            ("hudIsPlottableContact", self.plottable_body),
            ("hudHasContact", self.has_contact_body),
            ("clearHudHover", self.clear_hover_body),
            ("pruneHudHover", self.prune_hover_body),
            ("hudScopeC interaction block", self.interaction_block),
        ):
            for pat, desc in forbidden:
                self.assertIsNone(
                    re.search(pat, src),
                    f"Found non-ES5 syntax ({desc}) in {name}",
                )

        combined_src = (
            "function hudIsPlottableContact(c)"
            + self.plottable_body
            + "\nfunction hudHasContact(k)"
            + self.has_contact_body
            + "\nfunction clearHudHover(resetPill)"
            + self.clear_hover_body
            + "\nfunction pruneHudHover()"
            + self.prune_hover_body
            + "\nfunction updateHudScope(cons)"
            + self.update_hud_body
            + "\nfunction setView(v)"
            + self.set_view_body
            + "\nfunction drawOpRig(now)"
            + self.draw_op_body
            + "\nfunction hudScopeLoop()"
            + self.hud_body
            + "\n"
            + self.interaction_block
        )
        res = _run_node(
            "new Function("
            + json.dumps(combined_src)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined_src,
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
        self.assertIn("if(!p5.focused)continue;", self.hud_body)
        self.assertNotIn("if(!p5.hovered)continue;", self.hud_body)
        self.assertNotIn("if(!p5.hovered||p5.watched)continue;", self.hud_body)

    def test_plottability_predicate_shared_between_hud_has_contact_and_scope_loop(self):
        self.assertIn("hudIsPlottableContact(", self.has_contact_body)
        self.assertIn("hudIsPlottableContact", self.hud_body)
        self.assertIn("isValidSig", self.plottable_body)
        self.assertIn("isFinite(c.mhz)", self.plottable_body)
        self.assertIn("c.mhz<=0", self.plottable_body)
        self.assertNotIn('c.type==="LTE CELL"', self.plottable_body)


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

            # Enter opens Contact Drawer for active HUD_HOVER and moves focus to #drawer
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)
            drawer_state = page.evaluate(
                """() => ({
                    display: window.getComputedStyle(document.getElementById("drawer")).display,
                    drawk: window.DRAWK,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertNotEqual(drawer_state["display"], "none")
            self.assertEqual(drawer_state["drawk"], expected_x_order[1])
            self.assertEqual(drawer_state["activeId"], "drawer")

            # First Escape closes #drawer and restores focus to #hudScopeC
            page.keyboard.press("Escape")
            after_esc1 = page.evaluate(
                """() => ({
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(after_esc1["drawerDisplay"], "none")
            self.assertEqual(after_esc1["activeId"], "hudScopeC")

            # Even if user re-focuses #hudScopeC while #drawer is open and HUD_HOVER is set,
            # the 1st Escape clears HUD_HOVER AND bubbles to close #drawer
            page.evaluate(
                """() => {
                    window.openDrawer("w:aa:00:00:00:00:02");
                }"""
            )
            page.wait_for_timeout(120)
            page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    sc.focus();
                    window.HUD_HOVER = "w:aa:00:00:00:00:02";
                    var rows = document.querySelectorAll("#cb .row");
                    for (var i = 0; i < rows.length; i++) {
                        rows[i].classList.toggle("hi", rows[i].getAttribute("data-k") === "w:aa:00:00:00:00:02");
                    }
                }"""
            )
            page.keyboard.press("Escape")
            after_refocus_esc = page.evaluate(
                """() => ({
                    hover: window.HUD_HOVER,
                    hiCount: document.querySelectorAll("#cb .row.hi").length,
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                })"""
            )
            self.assertIsNone(after_refocus_esc["hover"])
            self.assertEqual(after_refocus_esc["hiCount"], 0)
            self.assertEqual(after_refocus_esc["drawerDisplay"], "none")

            # With no overlay open, Escape on #hudScopeC clears HUD_HOVER and stops propagation
            page.evaluate(
                """() => {
                    window._testDocEscCount = 0;
                    window._testDocEscFn = function(ev) {
                        if (ev.key === "Escape") window._testDocEscCount++;
                    };
                    document.addEventListener("keydown", window._testDocEscFn);
                    document.getElementById("hudScopeC").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")
            self.assertEqual(read_hover_and_hi()["hover"], expected_x_order[0])
            page.keyboard.press("Escape")
            no_ovl_esc = page.evaluate(
                """() => {
                    document.removeEventListener("keydown", window._testDocEscFn);
                    return {
                        hover: window.HUD_HOVER,
                        hiCount: document.querySelectorAll("#cb .row.hi").length,
                        docEscCount: window._testDocEscCount
                    };
                }"""
            )
            self.assertIsNone(no_ovl_esc["hover"])
            self.assertEqual(no_ovl_esc["hiCount"], 0)
            self.assertEqual(no_ovl_esc["docEscCount"], 0)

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

    def test_multi_row_hovered_lock_border_clearance_desktop_and_compact(self):
        cases = [
            ("desktop", {"width": 1280, "height": 800}, None),
            ("compact_viewport", {"width": 1024, "height": 600}, None),
            ("compact_height_220", {"width": 1024, "height": 600}, 220),
        ]
        for label, viewport, forced_h in cases:
            with self.subTest(case=label):
                ctx, page, errors = self._open_hud_page(viewport=viewport)
                try:
                    res = page.evaluate(
                        """(forcedH) => {
                            var origDateNow = Date.now;
                            var simNow = 1766000000000;
                            Date.now = function() { return simNow; };
                            var sc = document.getElementById("hudScopeC");
                            var sctx = sc.getContext("2d");
                            var origStrokeRect = sctx.strokeRect;
                            var origFillRect = sctx.fillRect;
                            try {
                                window.VIEW = "hud";
                                window.TM.on = false;
                                window.TM.play = false;
                                window.IS_CACHED = false;
                                window.lastMsg = simNow;
                                // 7 closely spaced 2.4 GHz watched emitters force vertical [LOCK] stacking and +N LOCK pill
                                var wifi = [
                                    { bssid: "aa:bb:cc:77:00:01", ssid: "LOCK_CH01", mhz: 2412, chan: 1, rssi: -18, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:02", ssid: "LOCK_CH02", mhz: 2417, chan: 2, rssi: -22, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:03", ssid: "LOCK_CH03", mhz: 2422, chan: 3, rssi: -26, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:04", ssid: "LOCK_CH04", mhz: 2427, chan: 4, rssi: -30, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:05", ssid: "LOCK_CH05", mhz: 2432, chan: 5, rssi: -34, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:06", ssid: "LOCK_CH06", mhz: 2437, chan: 6, rssi: -38, first: simNow / 1000 - 60, last: simNow / 1000 },
                                    { bssid: "aa:bb:cc:77:00:07", ssid: "LOCK_CH07", mhz: 2442, chan: 7, rssi: -42, first: simNow / 1000 - 60, last: simNow / 1000 }
                                ];
                                var watch = {};
                                for (var wi = 0; wi < wifi.length; wi++) watch["w:" + wifi[wi].bssid] = 1;
                                window.WATCH = watch;
                                window.HUD_HOVER = null;
                                window.HISTS = {};
                                window.M = {
                                    ts: simNow / 1000,
                                    state: { lte_cells: [] },
                                    watchdog: { alerts: [] },
                                    wifi: wifi,
                                    cells: []
                                };
                                window.render();
                                if (forcedH) {
                                    sc.style.height = forcedH + "px";
                                    sc._logH = forcedH;
                                    window.updateHudScopePlot(window.HUD_SCOPE_PLOT.W, forcedH);
                                }

                                function traceWithHover(hoverKey) {
                                    var whiteBorders = [];
                                    var cyanBorders = [];
                                    var freqChips = [];
                                    var lockPills = [];
                                    window.HUD_HOVER = hoverKey;
                                    sctx.fillRect = function(x, y, w, h) {
                                        var fs = String(this.fillStyle).toLowerCase();
                                        if (fs === "#0b1120" && y === 10 && h === 15 && w === 84) {
                                            freqChips.push({ x: x, y: y, w: w, h: h });
                                        }
                                        if (fs === "#e21b79" && y === 1 && h === 24) {
                                            lockPills.push({ x: x, y: y, w: w, h: h });
                                        }
                                        return origFillRect.apply(this, arguments);
                                    };
                                    sctx.strokeRect = function(x, y, w, h) {
                                        var st = String(this.strokeStyle).toLowerCase();
                                        if (st === "#ffffff" && h === 31 && this.lineWidth === 1) {
                                            whiteBorders.push({
                                                l: x - 0.5, r: x + w + 0.5,
                                                t: y - 0.5, b: y + h + 0.5,
                                                bty: y + 1.5
                                            });
                                        } else if (st === "#2dccd3" && h === 34 && this.lineWidth === 2) {
                                            cyanBorders.push({
                                                l: x - 1, r: x + w + 1,
                                                t: y - 1, b: y + h + 1,
                                                bty: y + 3
                                            });
                                        }
                                        return origStrokeRect.apply(this, arguments);
                                    };
                                    try {
                                        window.hudScopeLoop();
                                    } finally {
                                        sctx.strokeRect = origStrokeRect;
                                        sctx.fillRect = origFillRect;
                                    }
                                    return {
                                        whiteBorders: whiteBorders,
                                        cyanBorders: cyanBorders,
                                        freqChips: freqChips,
                                        lockPills: lockPills,
                                        plot: {
                                            H: window.HUD_SCOPE_PLOT.H,
                                            SH: window.HUD_SCOPE_PLOT.SH,
                                            topY: window.HUD_SCOPE_PLOT.baseNear - window.HUD_SCOPE_PLOT.peakH
                                        }
                                    };
                                }

                                return {
                                    hoverFirst: traceWithHover("w:aa:bb:cc:77:00:01"),
                                    hoverSecond: traceWithHover("w:aa:bb:cc:77:00:02")
                                };
                            } finally {
                                Date.now = origDateNow;
                            }
                        }""",
                        forced_h,
                    )
                    self.assertEqual(errors, [], f"Unexpected browser errors ({label}): {errors}")

                    for sub_key in ("hoverFirst", "hoverSecond"):
                        tr = res[sub_key]
                        whites = tr["whiteBorders"]
                        cyans = tr["cyanBorders"]
                        self.assertEqual(len(cyans), 1, f"Expected 1 hovered cyan border ({label}/{sub_key})")
                        distinct_rows = sorted(set(round(w["bty"]) for w in whites))
                        self.assertGreaterEqual(
                            len(distinct_rows),
                            2,
                            f"Expected >= 2 stacked [LOCK] lanes ({label}/{sub_key}), got {distinct_rows}",
                        )
                        cyan = cyans[0]
                        # Cyan top edge must stay strictly below freq chip (y=10..25) and +N LOCK pill (y=1..25)
                        self.assertGreaterEqual(
                            cyan["t"],
                            26,
                            f"Cyan border top {cyan['t']} collided with top margin chips ({label}/{sub_key})",
                        )
                        for chip in tr["freqChips"]:
                            self.assertGreater(cyan["t"], chip["y"] + chip["h"])
                        for pill in tr["lockPills"]:
                            self.assertGreater(cyan["t"], pill["y"] + pill["h"])

                        # Must keep >= 2px vertical clearance from every other horizontally overlapping [LOCK] white border
                        for wb in whites:
                            if abs(wb["bty"] - cyan["bty"]) < 0.5 and abs(wb["l"] - (cyan["l"] + 2)) < 0.5:
                                continue  # Same box's own inner white border
                            if cyan["l"] < wb["r"] and cyan["r"] > wb["l"]:
                                v_gap = max(wb["t"] - cyan["b"], cyan["t"] - wb["b"])
                                self.assertGreaterEqual(
                                    v_gap,
                                    2.0,
                                    f"Cyan border {cyan} overlapped adjacent white border {wb} (gap={v_gap}) ({label}/{sub_key})",
                                )
                        # Must stay within plot area without clipping
                        self.assertLessEqual(cyan["b"], tr["plot"]["SH"])
                finally:
                    ctx.close()

    def test_cb_pointer_hover_clears_keyboard_hi_and_mouseleave_resets(self):
        ctx, page, errors = self._open_hud_page()
        try:
            page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.WATCH = { "w:aa:11:00:00:00:02": 1 };
                    window.HUD_HOVER = null;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:11:00:00:00:01", ssid: "ROW_ONE", mhz: 2412, chan: 1, rssi: -45, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:11:00:00:00:02", ssid: "ROW_TWO", mhz: 2462, chan: 11, rssi: -38, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:11:00:00:00:03", ssid: "ROW_THREE", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    document.getElementById("hudScopeC").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")

            def read_state():
                return page.evaluate(
                    """() => {
                        var hi = [];
                        var rows = document.querySelectorAll("#cb .row.hi");
                        for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                        return { hover: window.HUD_HOVER, hi: hi };
                    }"""
                )

            kb_state = read_state()
            self.assertEqual(kb_state["hover"], "w:aa:11:00:00:00:01")
            self.assertEqual(kb_state["hi"], ["w:aa:11:00:00:00:01"])

            # Pointer hover over a different contact row in #cb must clear the prior keyboard .hi highlight
            page.evaluate(
                """() => {
                    var target = document.querySelector('#cb .row[data-k="w:aa:11:00:00:00:03"]');
                    target.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                }"""
            )
            ptr_state = read_state()
            self.assertEqual(ptr_state["hover"], "w:aa:11:00:00:00:03")
            self.assertEqual(ptr_state["hi"], ["w:aa:11:00:00:00:03"])

            # Pointer leaving #cb clears both HUD_HOVER and .hi
            page.evaluate(
                """() => {
                    var cb = document.getElementById("cb");
                    cb.dispatchEvent(new MouseEvent("mouseleave", { bubbles: false }));
                }"""
            )
            leave_state = read_state()
            self.assertIsNone(leave_state["hover"])
            self.assertEqual(leave_state["hi"], [])

            # Fallback: stale .hi with HUD_HOVER === null is still cleared on cb.onmouseleave
            page.evaluate(
                """() => {
                    var target = document.querySelector('#cb .row[data-k="w:aa:11:00:00:00:02"]');
                    target.classList.add("hi");
                    window.HUD_HOVER = null;
                    document.getElementById("cb").dispatchEvent(new MouseEvent("mouseleave", { bubbles: false }));
                }"""
            )
            fallback_state = read_state()
            self.assertIsNone(fallback_state["hover"])
            self.assertEqual(fallback_state["hi"], [])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_stale_hover_pruned_on_telemetry_update_and_enter_guarded(self):
        ctx, page, errors = self._open_hud_page()
        try:
            contact_requests = []
            page.on(
                "request",
                lambda req: contact_requests.append(req.url)
                if "/api/contact" in req.url
                else None,
            )

            # Seed 2 live contacts and hover the first via keyboard
            page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.WATCH = {};
                    window.HUD_HOVER = null;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:dd:ee:01", ssid: "VANISH_AP", mhz: 2412, chan: 1, rssi: -42, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:dd:ee:02", ssid: "STAY_AP", mhz: 5180, chan: 36, rssi: -54, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    document.getElementById("hudScopeC").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(300)

            before_drop = page.evaluate(
                """() => {
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        hover: window.HUD_HOVER,
                        hi: hi,
                        opFocus: document.getElementById("opFocus").textContent,
                        opState: document.getElementById("opState").textContent
                    };
                }"""
            )
            self.assertEqual(before_drop["hover"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(before_drop["hi"], ["w:aa:bb:cc:dd:ee:01"])
            self.assertEqual(before_drop["opFocus"], "VANISH_AP")
            self.assertEqual(before_drop["opState"], "TARGET LOCK")

            # Drop VANISH_AP from live telemetry and re-render (invokes updateHudScope)
            page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.lastMsg = Date.now();
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:dd:ee:02", ssid: "STAY_AP", mhz: 5180, chan: 36, rssi: -54, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                }"""
            )
            page.wait_for_timeout(300)

            after_drop = page.evaluate(
                """() => {
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        hover: window.HUD_HOVER,
                        hi: hi,
                        opFocus: document.getElementById("opFocus").textContent,
                        opState: document.getElementById("opState").textContent
                    };
                }"""
            )
            self.assertIsNone(after_drop["hover"])
            self.assertEqual(after_drop["hi"], [])
            self.assertEqual(after_drop["opFocus"], "WIDEBAND SCAN")
            self.assertEqual(after_drop["opState"], "TRACKING 1")

            # Defensive check: even if HUD_HOVER is forcibly set to a vanished contact,
            # drawOpRig must not show TARGET LOCK and Enter must not openDrawer or fetch /api/contact
            page.evaluate(
                """() => {
                    window._testOpenDrawerCalls = [];
                    window._origOpenDrawer = window.openDrawer;
                    window.openDrawer = function(k) {
                        window._testOpenDrawerCalls.push(k);
                        return window._origOpenDrawer.apply(this, arguments);
                    };
                    window.HUD_HOVER = "w:aa:bb:cc:dd:ee:01";
                    window.lastMsg = Date.now();
                    if (typeof window._opSchedule === "function") window._opSchedule();
                }"""
            )
            page.wait_for_timeout(300)

            stale_rig = page.evaluate(
                """() => ({
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertEqual(stale_rig["opFocus"], "WIDEBAND SCAN")
            self.assertNotEqual(stale_rig["opState"], "TARGET LOCK")

            page.evaluate('() => { document.getElementById("hudScopeC").focus(); }')
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)

            after_enter = page.evaluate(
                """() => {
                    window.openDrawer = window._origOpenDrawer;
                    return {
                        hover: window.HUD_HOVER,
                        openCalls: window._testOpenDrawerCalls,
                        drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                    };
                }"""
            )
            self.assertIsNone(after_enter["hover"])
            self.assertEqual(after_enter["openCalls"], [])
            self.assertEqual(after_enter["drawerDisplay"], "none")
            self.assertEqual(contact_requests, [])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_set_view_clears_hud_hover_and_overflow_pill(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 412, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:88:00:01", ssid: "W_ONE", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:02", ssid: "W_TWO", mhz: 2437, chan: 6, rssi: -35, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:03", ssid: "W_THREE", mhz: 2462, chan: 11, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:04", ssid: "W_FOUR", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = "w:aa:bb:cc:88:00:01";
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    var row = document.querySelector('#cb .row[data-k="w:aa:bb:cc:88:00:01"]');
                    if (row) row.classList.add("hi");

                    var beforePill = window.HUD_OVERFLOW_PILL ? {
                        w: window.HUD_OVERFLOW_PILL.w,
                        keys: window.HUD_OVERFLOW_PILL.keys.slice()
                    } : null;

                    var opCalls = 0;
                    var origOp = window._opSchedule;
                    window._opSchedule = function() {
                        opCalls++;
                        if (typeof origOp === "function") return origOp.apply(this, arguments);
                    };
                    try {
                        window.setView("wifi");
                    } finally {
                        window._opSchedule = origOp;
                    }

                    return {
                        beforePill: beforePill,
                        afterHover: window.HUD_HOVER,
                        afterPill: window.HUD_OVERFLOW_PILL,
                        afterHiCount: document.querySelectorAll("#cb .row.hi").length,
                        opCalls: opCalls
                    };
                }"""
            )
            self.assertIsNotNone(res["beforePill"])
            self.assertGreater(res["beforePill"]["w"], 0)
            self.assertGreaterEqual(len(res["beforePill"]["keys"]), 2)
            self.assertIsNone(res["afterHover"])
            self.assertIsNone(res["afterPill"])
            self.assertEqual(res["afterHiCount"], 0)
            self.assertGreaterEqual(res["opCalls"], 1)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_overflow_lock_pill_interactive_at_412x800(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 412, "height": 800})
        try:
            setup = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:99:00:01", ssid: "LOCK_01", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:99:00:02", ssid: "LOCK_02", mhz: 2437, chan: 6, rssi: -35, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:99:00:03", ssid: "LOCK_03", mhz: 2462, chan: 11, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:99:00:04", ssid: "LOCK_04", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:99:00:05", ssid: "LOCK_05", mhz: 5745, chan: 149, rssi: -65, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var logW = window.HUD_SCOPE_PLOT.W;
                    var logH = window.HUD_SCOPE_PLOT.H;
                    var scaleX = r.width / logW;
                    var scaleY = r.height / logH;
                    var cssX = r.left + ((p.x + p.w * 0.5) * scaleX);
                    var cssY = r.top + ((p.y + p.h * 0.5) * scaleY);
                    var aboveY = r.top + (p.y * scaleY) - 1;
                    var belowY = r.top + ((p.y + p.h) * scaleY) + 2;

                    // Pointer move over pill should set pointer cursor without clobbering hover/pin
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: cssX, clientY: cssY, bubbles: true }));
                    var pillCursor = sc.style.cursor;
                    var hoverAfterMove = window.HUD_HOVER;

                    // Expanded hit area: 3 CSS px left and 1 CSS px above visual pill still hit pill
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: r.left + (p.x * scaleX) - 3, clientY: aboveY, bubbles: true }));
                    var expandedCursor = sc.style.cursor;

                    // 5px below visual pill over empty canvas is outside pill hit area
                    var belowPillCssY = r.top + ((p.y + p.h + 5) * scaleY);
                    var emptyCanvasCssX = r.left + (18 * scaleX);

                    return {
                        pill: { x: p.x, y: p.y, w: p.w, h: p.h, keys: p.keys.slice(), cycleKeys: p.cycleKeys.slice(), label: p.label },
                        cssX: cssX,
                        cssY: cssY,
                        aboveY: aboveY,
                        belowY: belowY,
                        belowPillCssY: belowPillCssY,
                        emptyCanvasCssX: emptyCanvasCssX,
                        pillCursor: pillCursor,
                        expandedCursor: expandedCursor,
                        hoverAfterMove: hoverAfterMove
                    };
                }"""
            )
            self.assertEqual(setup["pill"]["y"], 1)
            self.assertEqual(setup["pill"]["h"], 24)
            self.assertGreater(setup["pill"]["w"], 0)
            self.assertEqual(setup["pill"]["label"], "+3 LOCK")
            self.assertEqual(
                setup["pill"]["cycleKeys"],
                ["w:aa:bb:cc:99:00:03", "w:aa:bb:cc:99:00:04", "w:aa:bb:cc:99:00:05"],
            )
            self.assertEqual(setup["pillCursor"], "pointer")
            self.assertEqual(setup["expandedCursor"], "pointer")
            self.assertIsNone(setup["hoverAfterMove"])

            def click_pill_and_read():
                return page.evaluate(
                    """() => {
                        var sc = document.getElementById("hudScopeC");
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var logW = window.HUD_SCOPE_PLOT.W;
                        var logH = window.HUD_SCOPE_PLOT.H;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / logW));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / logH));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        window.hudScopeLoop();
                        var hi = [];
                        var rows = document.querySelectorAll("#cb .row.hi");
                        for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            hi: hi,
                            nextKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.keys.slice() : null,
                            pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                            drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                        };
                    }"""
                )

            # Click 1 pins LOCK_03 (+3 LOCK · 1/3)
            click1 = click_pill_and_read()
            self.assertEqual(click1["pinned"], "w:aa:bb:cc:99:00:03")
            self.assertIsNone(click1["hover"])
            self.assertEqual(click1["hi"], ["w:aa:bb:cc:99:00:03"])
            self.assertEqual(click1["pillLabel"], "+3 LOCK \u00b7 1/3")
            self.assertEqual(click1["drawerDisplay"], "none")
            self.assertIsNotNone(click1["nextKeys"])
            self.assertNotIn("w:aa:bb:cc:99:00:03", click1["nextKeys"])

            # Moving pointer 5px below the pill and dispatching mouseleave must preserve pinned lock & #cb .row.hi
            after_move = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    var cb = document.getElementById("cb");
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: pt.emptyX, clientY: pt.belowY, bubbles: true }));
                    var cursorBelow = sc.style.cursor;
                    sc.dispatchEvent(new MouseEvent("mouseleave", { bubbles: true }));
                    cb.dispatchEvent(new MouseEvent("mouseleave", { bubbles: true }));
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        hi: hi,
                        cursorBelow: cursorBelow,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };
                }""",
                {"emptyX": setup["emptyCanvasCssX"], "belowY": setup["belowPillCssY"]},
            )
            self.assertEqual(after_move["pinned"], "w:aa:bb:cc:99:00:03")
            self.assertIsNone(after_move["hover"])
            self.assertEqual(after_move["hi"], ["w:aa:bb:cc:99:00:03"])
            self.assertEqual(after_move["cursorBelow"], "")
            self.assertEqual(after_move["pillLabel"], "+3 LOCK \u00b7 1/3")

            # Click 2 -> LOCK_04 (+3 LOCK · 2/3)
            click2 = click_pill_and_read()
            self.assertEqual(click2["pinned"], "w:aa:bb:cc:99:00:04")
            self.assertEqual(click2["hi"], ["w:aa:bb:cc:99:00:04"])
            self.assertEqual(click2["pillLabel"], "+3 LOCK \u00b7 2/3")
            self.assertEqual(click2["drawerDisplay"], "none")
            self.assertIsNotNone(click2["nextKeys"])

            # Near-miss tap 1 CSS px above visual pill -> LOCK_05 (+3 LOCK · 3/3) without opening #drawer
            click_above = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                    sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: pt.y, bubbles: true }));
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        hi: hi,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                    };
                }""",
                {"y": setup["aboveY"]},
            )
            self.assertEqual(click_above["pinned"], "w:aa:bb:cc:99:00:05")
            self.assertEqual(click_above["hi"], ["w:aa:bb:cc:99:00:05"])
            self.assertEqual(click_above["pillLabel"], "+3 LOCK \u00b7 3/3")
            self.assertEqual(click_above["drawerDisplay"], "none")

            # Near-miss tap 2 CSS px below visual pill -> unpins on wrap (+3 LOCK)
            click_below = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                    sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: pt.y, bubbles: true }));
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        cursor: window.HUD_OVERFLOW_CURSOR,
                        hi: hi,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                    };
                }""",
                {"y": setup["belowY"]},
            )
            self.assertIsNone(click_below["pinned"])
            self.assertIsNone(click_below["hover"])
            self.assertEqual(click_below["cursor"], -1)
            self.assertEqual(click_below["hi"], [])
            self.assertEqual(click_below["pillLabel"], "+3 LOCK")
            self.assertEqual(click_below["drawerDisplay"], "none")

            # Next tap re-enters cycle at LOCK_03 (+3 LOCK · 1/3)
            repin1 = click_pill_and_read()
            self.assertEqual(repin1["pinned"], "w:aa:bb:cc:99:00:03")
            self.assertEqual(repin1["hi"], ["w:aa:bb:cc:99:00:03"])
            self.assertEqual(repin1["pillLabel"], "+3 LOCK \u00b7 1/3")

            # Clicking empty canvas clears HUD_PINNED_LOCK and #cb .row.hi
            after_empty_click = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    sc.dispatchEvent(new MouseEvent("click", { clientX: pt.emptyX, clientY: pt.belowY, bubbles: true }));
                    window.hudScopeLoop();
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        hiCount: document.querySelectorAll("#cb .row.hi").length,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };
                }""",
                {"emptyX": setup["emptyCanvasCssX"], "belowY": setup["belowPillCssY"]},
            )
            self.assertIsNone(after_empty_click["pinned"])
            self.assertIsNone(after_empty_click["hover"])
            self.assertEqual(after_empty_click["hiCount"], 0)
            self.assertEqual(after_empty_click["pillLabel"], "+3 LOCK")

            # Sleep mode (SCENE="sleep") multi-click cycling visits every overflow target, unpins on wrap, and re-enters
            sleep_cycle = page.evaluate(
                """() => {
                    window.SCENE = "sleep";
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.hudScopeLoop();
                    var sc = document.getElementById("hudScopeC");
                    var visited = [];
                    for (var step = 0; step < 5; step++) {
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        window.hudScopeLoop();
                        visited.push(window.HUD_PINNED_LOCK);
                    }
                    window.SCENE = "live";
                    return visited;
                }"""
            )
            self.assertEqual(
                sleep_cycle,
                [
                    "w:aa:bb:cc:99:00:03",
                    "w:aa:bb:cc:99:00:04",
                    "w:aa:bb:cc:99:00:05",
                    None,
                    "w:aa:bb:cc:99:00:03",
                ],
            )

            # Re-pin LOCK_03 then drop watched count to <= maxLbl: clears pill and prunes dropped pinned contact
            click_pill_and_read()
            cleared = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:99:00:01", ssid: "LOCK_01", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:02", ssid: "LOCK_02", mhz: 2437, chan: 6, rssi: -35, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    return {
                        pill: window.HUD_OVERFLOW_PILL,
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        hiCount: document.querySelectorAll("#cb .row.hi").length
                    };
                }"""
            )
            self.assertIsNone(cleared["pill"])
            self.assertIsNone(cleared["pinned"])
            self.assertIsNone(cleared["hover"])
            self.assertEqual(cleared["hiCount"], 0)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_overflow_lock_pill_desktop_1280x800_and_tablet_760x800_and_lifecycle(self):
        for width in (1280, 760):
            ctx, page, errors = self._open_hud_page(viewport={"width": width, "height": 800})
            try:
                setup = page.evaluate(
                    """() => {
                        var nowSec = Date.now() / 1000;
                        window.VIEW = "hud";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = Date.now();
                        var wifi = [
                            { bssid: "aa:bb:cc:99:00:01", ssid: "LOCK_01", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:02", ssid: "LOCK_02", mhz: 2437, chan: 6, rssi: -31, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:03", ssid: "LOCK_03", mhz: 2462, chan: 11, rssi: -37, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:04", ssid: "LOCK_04", mhz: 5180, chan: 36, rssi: -43, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:05", ssid: "LOCK_05", mhz: 5240, chan: 48, rssi: -49, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:06", ssid: "LOCK_06", mhz: 5500, chan: 100, rssi: -55, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:07", ssid: "LOCK_07", mhz: 5745, chan: 149, rssi: -61, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:99:00:08", ssid: "LOCK_08", mhz: 5785, chan: 157, rssi: -67, first: nowSec - 60, last: nowSec }
                        ];
                        var watch = {};
                        for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                        window.WATCH = watch;
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        window.HUD_OVERFLOW_CURSOR = -1;
                        window.HISTS = {};
                        window.M = {
                            ts: nowSec,
                            state: { lte_cells: [] },
                            watchdog: { alerts: [] },
                            wifi: wifi,
                            cells: []
                        };
                        window.render();
                        window.hudScopeLoop();
                        var p = window.HUD_OVERFLOW_PILL;
                        return {
                            cycleKeys: p ? p.cycleKeys.slice() : null,
                            label: p ? p.label : null,
                            pillX: p ? p.x : null
                        };
                    }"""
                )
                expected_cycle = (
                    ["w:aa:bb:cc:99:00:07", "w:aa:bb:cc:99:00:08"]
                    if width == 1280
                    else [
                        "w:aa:bb:cc:99:00:05",
                        "w:aa:bb:cc:99:00:06",
                        "w:aa:bb:cc:99:00:07",
                        "w:aa:bb:cc:99:00:08",
                    ]
                )
                expected_n = len(expected_cycle)
                self.assertEqual(
                    setup["cycleKeys"],
                    expected_cycle,
                    f"Unexpected cycleKeys at width={width}",
                )
                self.assertEqual(setup["label"], f"+{expected_n} LOCK")

                def click_pill():
                    return page.evaluate(
                        """() => {
                            var sc = document.getElementById("hudScopeC");
                            var r = sc.getBoundingClientRect();
                            var p = window.HUD_OVERFLOW_PILL;
                            var logW = window.HUD_SCOPE_PLOT.W;
                            var logH = window.HUD_SCOPE_PLOT.H;
                            var cx = r.left + ((p.x + p.w * 0.5) * (r.width / logW));
                            var cy = r.top + ((p.y + p.h * 0.5) * (r.height / logH));
                            sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                            window.hudScopeLoop();
                            var hi = [];
                            var rows = document.querySelectorAll("#cb .row.hi");
                            for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                            return {
                                pinned: window.HUD_PINNED_LOCK,
                                hover: window.HUD_HOVER,
                                cursor: window.HUD_OVERFLOW_CURSOR,
                                hi: hi,
                                keys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.keys.slice() : null,
                                label: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                                pillX: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.x : null
                            };
                        }"""
                    )

                for idx, target_key in enumerate(expected_cycle):
                    ck = click_pill()
                    self.assertEqual(ck["pinned"], target_key)
                    self.assertEqual(ck["hi"], [target_key])
                    self.assertEqual(ck["label"], f"+{expected_n} LOCK \u00b7 {idx + 1}/{expected_n}")

                wrap_ck = click_pill()
                self.assertIsNone(wrap_ck["pinned"])
                self.assertIsNone(wrap_ck["hover"])
                self.assertEqual(wrap_ck["cursor"], -1)
                self.assertEqual(wrap_ck["hi"], [])
                self.assertEqual(wrap_ck["label"], f"+{expected_n} LOCK")
                if width == 1280:
                    # Target 6 (displaced while pinned) is restored to placedCallouts on unpin
                    self.assertNotIn("w:aa:bb:cc:99:00:06", wrap_ck["keys"])

                repin_ck = click_pill()
                self.assertEqual(repin_ck["pinned"], expected_cycle[0])
                self.assertEqual(repin_ck["hi"], [expected_cycle[0]])
                self.assertEqual(repin_ck["label"], f"+{expected_n} LOCK \u00b7 1/{expected_n}")

                if width == 1280:
                    # 5px below pill mousemove + mouseleave keeps LOCK_07 pinned
                    persisted = page.evaluate(
                        """() => {
                            var sc = document.getElementById("hudScopeC");
                            var r = sc.getBoundingClientRect();
                            var p = window.HUD_OVERFLOW_PILL;
                            var logW = window.HUD_SCOPE_PLOT.W;
                            var logH = window.HUD_SCOPE_PLOT.H;
                            var mx = r.left + (18 * (r.width / logW));
                            var my = r.top + ((p.y + p.h + 5) * (r.height / logH));
                            sc.dispatchEvent(new MouseEvent("mousemove", { clientX: mx, clientY: my, bubbles: true }));
                            sc.dispatchEvent(new MouseEvent("mouseleave", { bubbles: true }));
                            window.hudScopeLoop();
                            var hi = [];
                            var rows = document.querySelectorAll("#cb .row.hi");
                            for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                            return { pinned: window.HUD_PINNED_LOCK, hover: window.HUD_HOVER, hi: hi };
                        }"""
                    )
                    self.assertEqual(persisted["pinned"], "w:aa:bb:cc:99:00:07")
                    self.assertIsNone(persisted["hover"])
                    self.assertEqual(persisted["hi"], ["w:aa:bb:cc:99:00:07"])

                    # Enter on #hudScopeC opens drawer for pinned target and clears pinned + hover cleanly
                    page.evaluate('() => { document.getElementById("hudScopeC").focus(); }')
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(120)
                    after_enter = page.evaluate(
                        """() => ({
                            drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                            drawk: window.DRAWK,
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            hiCount: document.querySelectorAll("#cb .row.hi").length
                        })"""
                    )
                    self.assertEqual(after_enter["drawerDisplay"], "block")
                    self.assertEqual(after_enter["drawk"], "w:aa:bb:cc:99:00:07")
                    self.assertIsNone(after_enter["pinned"])
                    self.assertIsNone(after_enter["hover"])
                    self.assertEqual(after_enter["hiCount"], 0)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(60)

                    # Re-pin LOCK_07, ArrowRight steps from LOCK_07 to LOCK_08 (next in X order) and clears pin
                    click_pill()
                    page.evaluate('() => { document.getElementById("hudScopeC").focus(); }')
                    page.keyboard.press("ArrowRight")
                    after_arrow = page.evaluate(
                        """() => ({
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER
                        })"""
                    )
                    self.assertIsNone(after_arrow["pinned"])
                    self.assertEqual(after_arrow["hover"], "w:aa:bb:cc:99:00:08")

                    # Re-pin LOCK_07 then Escape clears pin and #cb .row.hi
                    click_pill()
                    page.keyboard.press("Escape")
                    after_esc = page.evaluate(
                        """() => ({
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            hiCount: document.querySelectorAll("#cb .row.hi").length
                        })"""
                    )
                    self.assertIsNone(after_esc["pinned"])
                    self.assertIsNone(after_esc["hover"])
                    self.assertEqual(after_esc["hiCount"], 0)

                    # Re-pin LOCK_07 then unwatch it: pruneHudHover clears pin
                    click_pill()
                    after_unwatch = page.evaluate(
                        """() => {
                            delete window.WATCH["w:aa:bb:cc:99:00:07"];
                            window.updateHudScope(window.HUD_CONS);
                            window.hudScopeLoop();
                            return {
                                pinned: window.HUD_PINNED_LOCK,
                                hiCount: document.querySelectorAll("#cb .row.hi").length
                            };
                        }"""
                    )
                    self.assertIsNone(after_unwatch["pinned"])
                    self.assertEqual(after_unwatch["hiCount"], 0)

                    # Re-watch, re-pin, then switch view away from HUD: clears pin and pill
                    after_tab = page.evaluate(
                        """() => {
                            window.WATCH["w:aa:bb:cc:99:00:07"] = 1;
                            window.hudScopeLoop();
                            var sc = document.getElementById("hudScopeC");
                            var r = sc.getBoundingClientRect();
                            var p = window.HUD_OVERFLOW_PILL;
                            var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                            var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                            sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                            window.hudScopeLoop();
                            var beforePin = window.HUD_PINNED_LOCK;
                            window.setView("wifi");
                            return {
                                beforePin: beforePin,
                                afterPin: window.HUD_PINNED_LOCK,
                                afterHover: window.HUD_HOVER,
                                afterPill: window.HUD_OVERFLOW_PILL,
                                hiCount: document.querySelectorAll("#cb .row.hi").length
                            };
                        }"""
                    )
                    self.assertEqual(after_tab["beforePin"], "w:aa:bb:cc:99:00:07")
                    self.assertIsNone(after_tab["afterPin"])
                    self.assertIsNone(after_tab["afterHover"])
                    self.assertIsNone(after_tab["afterPill"])
                    self.assertEqual(after_tab["hiCount"], 0)

                self.assertEqual(errors, [], f"Unexpected browser errors at width={width}: {errors}")
            finally:
                ctx.close()

    def test_single_overflow_lock_toggle_unpin_and_restore_at_1280x800(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:77:00:01", ssid: "LOCK_01", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:02", ssid: "LOCK_02", mhz: 2437, chan: 6, rssi: -31, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:03", ssid: "LOCK_03", mhz: 2462, chan: 11, rssi: -37, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:04", ssid: "LOCK_04", mhz: 5180, chan: 36, rssi: -43, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:05", ssid: "LOCK_05", mhz: 5240, chan: 48, rssi: -49, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:06", ssid: "LOCK_06", mhz: 5500, chan: 100, rssi: -55, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:77:00:07", ssid: "LOCK_07", mhz: 5745, chan: 149, rssi: -61, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();

                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    function renderAndCapture() {
                        var labels = [];
                        var origFillText = sctx.fillText;
                        sctx.fillText = function(txt) {
                            labels.push(String(txt));
                            return origFillText.apply(this, arguments);
                        };
                        try {
                            window.hudScopeLoop();
                        } finally {
                            sctx.fillText = origFillText;
                        }
                        var hi = [];
                        var rows = document.querySelectorAll("#cb .row.hi");
                        for (var r = 0; r < rows.length; r++) hi.push(rows[r].getAttribute("data-k"));
                        var p = window.HUD_OVERFLOW_PILL;
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            cursor: window.HUD_OVERFLOW_CURSOR,
                            hi: hi,
                            pillLabel: p ? p.label : null,
                            keys: p ? p.keys.slice() : null,
                            cycleKeys: p ? p.cycleKeys.slice() : null,
                            labels: labels
                        };
                    }
                    function clickPill() {
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        return renderAndCapture();
                    }

                    var initial = renderAndCapture();
                    var click1 = clickPill();
                    var click2 = clickPill();
                    return { initial: initial, click1: click1, click2: click2 };
                }"""
            )
            initial = res["initial"]
            click1 = res["click1"]
            click2 = res["click2"]

            self.assertIsNone(initial["pinned"])
            self.assertEqual(initial["pillLabel"], "+1 LOCK")
            self.assertEqual(initial["cycleKeys"], ["w:aa:bb:cc:77:00:07"])
            self.assertIn("[LOCK] LOCK_06", initial["labels"])
            self.assertNotIn("[LOCK] LOCK_07", initial["labels"])

            # Click 1 pins LOCK_07 (+1 LOCK · 1/1), displacing LOCK_06
            self.assertEqual(click1["pinned"], "w:aa:bb:cc:77:00:07")
            self.assertIsNone(click1["hover"])
            self.assertEqual(click1["hi"], ["w:aa:bb:cc:77:00:07"])
            self.assertEqual(click1["pillLabel"], "+1 LOCK \u00b7 1/1")
            self.assertEqual(click1["cycleKeys"], ["w:aa:bb:cc:77:00:07"])
            self.assertIn("[LOCK] LOCK_07", click1["labels"])
            self.assertNotIn("[LOCK] LOCK_06", click1["labels"])

            # Click 2 unpins LOCK_07, resets pill to +1 LOCK, and restores LOCK_06 to placedCallouts
            self.assertIsNone(click2["pinned"])
            self.assertIsNone(click2["hover"])
            self.assertEqual(click2["cursor"], -1)
            self.assertEqual(click2["hi"], [])
            self.assertEqual(click2["pillLabel"], "+1 LOCK")
            self.assertEqual(click2["cycleKeys"], ["w:aa:bb:cc:77:00:07"])
            self.assertIn("[LOCK] LOCK_06", click2["labels"])
            self.assertNotIn("[LOCK] LOCK_07", click2["labels"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_crowded_slot_hits_overflow_cycle_alignment_at_520x800(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 520, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    // Place 5 watched targets (W1..W5) at 520x800 (maxLbl=4) with W2 in a crowded
                    // 5 GHz region surrounded by dense unwatched markers so slotHits skips W2 while
                    // lower-ranked W3 and W4 in clear regions get boxed.
                    var wifi = [
                        { bssid: "aa:bb:cc:52:00:01", ssid: "W1", mhz: 5825, chan: 165, rssi: -20, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:52:00:02", ssid: "W2", mhz: 5785, chan: 157, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:52:00:03", ssid: "W3", mhz: 2412, chan: 1, rssi: -30, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:52:00:04", ssid: "W4", mhz: 2462, chan: 11, rssi: -35, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:52:00:05", ssid: "W5", mhz: 900, chan: 1, rssi: -65, first: nowSec - 60, last: nowSec }
                    ];
                    // Add dense unwatched markers across 5 GHz and upper-2.4 GHz so W2 fails slotHits
                    // while W1, W3, and W4 fit in callout boxes.
                    var crowdFreqs = [2452, 2462, 2472, 5180, 5240, 5320, 5500, 5600, 5700, 5745, 5785, 5825];
                    var crowdRssis = [-18, -28, -38, -48, -58, -68, -78, -88];
                    var ci = 10;
                    for (var fi = 0; fi < crowdFreqs.length; fi++) {
                        for (var ri = 0; ri < crowdRssis.length; ri++) {
                            ci++;
                            var hex = (ci < 16 ? "0" : "") + ci.toString(16);
                            wifi.push({
                                bssid: "aa:bb:cc:52:01:" + hex,
                                ssid: "BG_" + ci,
                                mhz: crowdFreqs[fi],
                                chan: 149,
                                rssi: crowdRssis[ri],
                                first: nowSec - 60,
                                last: nowSec
                            });
                        }
                    }
                    var watch = {
                        "w:aa:bb:cc:52:00:01": 1,
                        "w:aa:bb:cc:52:00:02": 1,
                        "w:aa:bb:cc:52:00:03": 1,
                        "w:aa:bb:cc:52:00:04": 1,
                        "w:aa:bb:cc:52:00:05": 1
                    };
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();

                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    function renderAndCapture() {
                        var labels = [];
                        var origFillText = sctx.fillText;
                        sctx.fillText = function(txt) {
                            labels.push(String(txt));
                            return origFillText.apply(this, arguments);
                        };
                        try {
                            window.hudScopeLoop();
                        } finally {
                            sctx.fillText = origFillText;
                        }
                        var p = window.HUD_OVERFLOW_PILL;
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            pillLabel: p ? p.label : null,
                            keys: p ? p.keys.slice() : null,
                            cycleKeys: p ? p.cycleKeys.slice() : null,
                            labels: labels
                        };
                    }
                    function clickPill() {
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        return renderAndCapture();
                    }

                    var initial = renderAndCapture();
                    var firstPin = clickPill();
                    var secondUnpin = clickPill();
                    return { initial: initial, firstPin: firstPin, secondUnpin: secondUnpin };
                }"""
            )
            initial = res["initial"]
            first_pin = res["firstPin"]
            second_unpin = res["secondUnpin"]

            # Lower-ranked W5 is boxed while higher-ranked W2 is skipped by slotHits
            self.assertIn("[LOCK] W5", initial["labels"])
            self.assertNotIn("[LOCK] W2", initial["labels"])
            self.assertEqual(initial["cycleKeys"], ["w:aa:bb:cc:52:00:02"])
            self.assertNotIn("w:aa:bb:cc:52:00:05", initial["cycleKeys"])
            self.assertEqual(initial["cycleKeys"], initial["keys"])
            self.assertEqual(initial["pillLabel"], "+1 LOCK")

            # Click 1 pins skipped W2 (+1 LOCK · 1/1); click 2 unpins back to +1 LOCK
            self.assertEqual(first_pin["pinned"], "w:aa:bb:cc:52:00:02")
            self.assertEqual(first_pin["cycleKeys"], ["w:aa:bb:cc:52:00:02"])
            self.assertEqual(first_pin["pillLabel"], "+1 LOCK \u00b7 1/1")
            self.assertIsNone(second_unpin["pinned"])
            self.assertEqual(second_unpin["pillLabel"], "+1 LOCK")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_pinned_lock_waterfall_highlight_without_hover(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:88:00:01", ssid: "LOCK_01", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:02", ssid: "LOCK_02", mhz: 2437, chan: 6, rssi: -31, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:03", ssid: "LOCK_03", mhz: 2462, chan: 11, rssi: -37, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:04", ssid: "LOCK_04", mhz: 5180, chan: 36, rssi: -43, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:05", ssid: "LOCK_05", mhz: 5240, chan: 48, rssi: -49, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:06", ssid: "LOCK_06", mhz: 5500, chan: 100, rssi: -55, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:88:00:07", ssid: "LOCK_07", mhz: 5745, chan: 149, rssi: -61, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");

                    function captureWaterfallHighlight() {
                        var wfTints = [];
                        var wfGuides = [];
                        var curPath = [];
                        var curDash = [];
                        var orig = {
                            fillRect: sctx.fillRect,
                            beginPath: sctx.beginPath,
                            moveTo: sctx.moveTo,
                            lineTo: sctx.lineTo,
                            setLineDash: sctx.setLineDash,
                            stroke: sctx.stroke
                        };
                        sctx.fillRect = function(x, y, w, h) {
                            var fs = String(this.fillStyle).toLowerCase().replace(/\\s+/g, "");
                            if (y >= window.HUD_SCOPE_PLOT.SH && fs === "rgba(45,204,211,0.18)") {
                                wfTints.push({ x: x, y: y, w: w, h: h, fillStyle: this.fillStyle });
                            }
                            return orig.fillRect.apply(this, arguments);
                        };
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
                        sctx.stroke = function() {
                            var st = String(this.strokeStyle).toLowerCase();
                            if (
                                st === "#2dccd3" &&
                                curPath.length === 2 &&
                                curPath[0][1] >= window.HUD_SCOPE_PLOT.SH &&
                                curPath[1][1] >= window.HUD_SCOPE_PLOT.H - 1
                            ) {
                                wfGuides.push({ x: curPath[0][0], y0: curPath[0][1], y1: curPath[1][1], dash: curDash.slice() });
                            }
                            return orig.stroke.apply(this, arguments);
                        };
                        try {
                            window.hudScopeLoop();
                        } finally {
                            sctx.fillRect = orig.fillRect;
                            sctx.beginPath = orig.beginPath;
                            sctx.moveTo = orig.moveTo;
                            sctx.lineTo = orig.lineTo;
                            sctx.setLineDash = orig.setLineDash;
                            sctx.stroke = orig.stroke;
                        }
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            wfTints: wfTints,
                            wfGuides: wfGuides
                        };
                    }

                    function clickPill() {
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        return captureWaterfallHighlight();
                    }

                    var targetPeakX = null;
                    for (var k = 0; k < window.HUD_PEAKS.length; k++) {
                        if (window.HUD_PEAKS[k].c.skey === "w:aa:bb:cc:88:00:07") {
                            targetPeakX = window.HUD_PEAKS[k].x;
                            break;
                        }
                    }

                    var beforePin = captureWaterfallHighlight();
                    var pinned = clickPill();
                    var unpinned = clickPill();
                    return {
                        targetPeakX: targetPeakX,
                        beforePin: beforePin,
                        pinned: pinned,
                        unpinned: unpinned
                    };
                }"""
            )
            self.assertIsNotNone(res["targetPeakX"])
            self.assertEqual(res["beforePin"]["wfTints"], [])
            self.assertEqual(res["beforePin"]["wfGuides"], [])

            pinned = res["pinned"]
            self.assertEqual(pinned["pinned"], "w:aa:bb:cc:88:00:07")
            self.assertIsNone(pinned["hover"])
            self.assertEqual(len(pinned["wfTints"]), 1)
            self.assertEqual(len(pinned["wfGuides"]), 1)
            self.assertAlmostEqual(pinned["wfGuides"][0]["x"], round(res["targetPeakX"]) + 0.5, delta=1.5)
            self.assertEqual(pinned["wfGuides"][0]["dash"], [5, 3])
            self.assertLessEqual(pinned["wfTints"][0]["x"], res["targetPeakX"])
            self.assertGreaterEqual(pinned["wfTints"][0]["x"] + pinned["wfTints"][0]["w"], res["targetPeakX"])

            unpinned = res["unpinned"]
            self.assertIsNone(unpinned["pinned"])
            self.assertEqual(unpinned["wfTints"], [])
            self.assertEqual(unpinned["wfGuides"], [])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_overflow_pill_callout_overlap_reaches_unboxed_stronger_watched_contact(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 412, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    // Dense markers across lower lanes on a 360x220 plot block w2 (long tag) beside w1,
                    // while weaker w3 (short tag) at 5745 MHz IS boxed and w4 hits maxLbl=2.
                    var wifi = [
                        { bssid: "aa:bb:cc:aa:00:01", ssid: "LONG_WATCH_ONE", mhz: 2412, chan: 1, rssi: -18, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:aa:00:02", ssid: "LONG_WATCH_TWO", mhz: 2437, chan: 6, rssi: -22, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:aa:00:03", ssid: "W3", mhz: 5745, chan: 149, rssi: -38, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:aa:00:04", ssid: "LONG_WATCH_FOUR", mhz: 5500, chan: 100, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:11", ssid: "M1", mhz: 2412, chan: 1, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:12", ssid: "M2", mhz: 2427, chan: 4, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:13", ssid: "M3", mhz: 2447, chan: 8, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:14", ssid: "M4", mhz: 2462, chan: 11, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:15", ssid: "M5", mhz: 5180, chan: 36, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:16", ssid: "M6", mhz: 5260, chan: 52, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:17", ssid: "M7", mhz: 5500, chan: 100, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:18", ssid: "M8", mhz: 5660, chan: 132, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:19", ssid: "M9", mhz: 2412, chan: 1, rssi: -68, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:20", ssid: "M10", mhz: 2437, chan: 6, rssi: -68, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:21", ssid: "M11", mhz: 5180, chan: 36, rssi: -68, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:dd:00:22", ssid: "M12", mhz: 5500, chan: 100, rssi: -68, first: nowSec - 60, last: nowSec }
                    ];
                    window.WATCH = {
                        "w:aa:bb:cc:aa:00:01": 1,
                        "w:aa:bb:cc:aa:00:02": 1,
                        "w:aa:bb:cc:aa:00:03": 1,
                        "w:aa:bb:cc:aa:00:04": 1
                    };
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    var sc = document.getElementById("hudScopeC");
                    sc.style.width = "360px";
                    sc.style.height = "220px";
                    sc._logW = 360;
                    sc._logH = 220;
                    window.updateHudScopePlot(360, 220);
                    window.hudScopeLoop();

                    var initial = window.HUD_OVERFLOW_PILL ? {
                        keys: window.HUD_OVERFLOW_PILL.keys.slice(),
                        cycleKeys: window.HUD_OVERFLOW_PILL.cycleKeys.slice(),
                        label: window.HUD_OVERFLOW_PILL.label
                    } : null;

                    function clickPill() {
                        var r = sc.getBoundingClientRect();
                        var p = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                        var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        window.hudScopeLoop();
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            keys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.keys.slice() : null,
                            cycleKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.cycleKeys.slice() : null,
                            label: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                        };
                    }

                    var c1 = clickPill();
                    var c2 = clickPill();
                    var c3 = clickPill();
                    var c4 = clickPill();

                    // Live telemetry addition while pinned (c4 re-entered cycle and pinned OVLP_W2)
                    window.WATCH["w:aa:bb:cc:aa:00:05"] = 1;
                    window.M.wifi.push({ bssid: "aa:bb:cc:aa:00:05", ssid: "OVLP_W5", mhz: 5240, chan: 48, rssi: -62, first: nowSec - 60, last: nowSec });
                    window.render();
                    sc.style.width = "360px";
                    sc.style.height = "220px";
                    sc._logW = 360;
                    sc._logH = 220;
                    window.updateHudScopePlot(360, 220);
                    window.hudScopeLoop();
                    var afterAdd = {
                        pinned: window.HUD_PINNED_LOCK,
                        cycleKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.cycleKeys.slice() : null,
                        label: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };

                    // Live telemetry removal of OVLP_W4 while pinned
                    window.M.wifi = window.M.wifi.filter(function(a) { return a.bssid !== "aa:bb:cc:aa:00:04"; });
                    window.render();
                    sc.style.width = "360px";
                    sc.style.height = "220px";
                    sc._logW = 360;
                    sc._logH = 220;
                    window.updateHudScopePlot(360, 220);
                    window.hudScopeLoop();
                    var afterRemove = {
                        pinned: window.HUD_PINNED_LOCK,
                        cycleKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.cycleKeys.slice() : null,
                        label: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };

                    return {
                        initial: initial,
                        c1: c1,
                        c2: c2,
                        c3: c3,
                        c4: c4,
                        afterAdd: afterAdd,
                        afterRemove: afterRemove
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertIsNotNone(res["initial"])
            # w2 (unboxed due to overlap with w1) and w4 (unboxed due to maxLbl) must be the overflow cycle targets;
            # w3 (already boxed) must NOT be in cycleKeys.
            self.assertEqual(res["initial"]["keys"], ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:04"])
            self.assertEqual(res["initial"]["cycleKeys"], ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:04"])
            self.assertEqual(res["initial"]["label"], "+2 LOCK")

            self.assertEqual(res["c1"]["pinned"], "w:aa:bb:cc:aa:00:02")
            self.assertEqual(res["c1"]["cycleKeys"], ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:04"])
            self.assertEqual(res["c1"]["label"], "+2 LOCK \u00b7 1/2")

            self.assertEqual(res["c2"]["pinned"], "w:aa:bb:cc:aa:00:04")
            self.assertEqual(res["c2"]["cycleKeys"], ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:04"])
            self.assertEqual(res["c2"]["label"], "+2 LOCK \u00b7 2/2")

            # Click 3 wraps past last entry -> unpins; Click 4 re-enters cycle at w2
            self.assertIsNone(res["c3"]["pinned"])
            self.assertEqual(res["c3"]["label"], "+2 LOCK")
            self.assertEqual(res["c4"]["pinned"], "w:aa:bb:cc:aa:00:02")
            self.assertEqual(res["c4"]["label"], "+2 LOCK \u00b7 1/2")

            # Live telemetry addition includes w5; live removal drops w4 while keeping w2 pinned
            self.assertEqual(res["afterAdd"]["pinned"], "w:aa:bb:cc:aa:00:02")
            self.assertEqual(
                res["afterAdd"]["cycleKeys"],
                ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:04", "w:aa:bb:cc:aa:00:05"],
            )
            self.assertEqual(res["afterAdd"]["label"], "+3 LOCK \u00b7 1/3")

            self.assertEqual(res["afterRemove"]["pinned"], "w:aa:bb:cc:aa:00:02")
            self.assertEqual(
                res["afterRemove"]["cycleKeys"],
                ["w:aa:bb:cc:aa:00:02", "w:aa:bb:cc:aa:00:05"],
            )
            self.assertEqual(res["afterRemove"]["label"], "+2 LOCK \u00b7 1/2")
        finally:
            ctx.close()

    def test_overflow_pill_hover_clears_stale_unwatched_hover_before_click(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 412, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:bb:00:01", ssid: "HOV_W1", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:bb:00:02", ssid: "HOV_W2", mhz: 2437, chan: 6, rssi: -35, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:bb:00:03", ssid: "HOV_W3", mhz: 5180, chan: 36, rssi: -45, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:bb:00:04", ssid: "HOV_W4", mhz: 5745, chan: 149, rssi: -55, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:bb:00:99", ssid: "UNWATCHED_U1", mhz: 2462, chan: 11, rssi: -60, first: nowSec - 60, last: nowSec }
                    ];
                    window.WATCH = {
                        "w:aa:bb:cc:bb:00:01": 1,
                        "w:aa:bb:cc:bb:00:02": 1,
                        "w:aa:bb:cc:bb:00:03": 1,
                        "w:aa:bb:cc:bb:00:04": 1
                    };
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var scaleX = r.width / window.HUD_SCOPE_PLOT.W;
                    var scaleY = r.height / window.HUD_SCOPE_PLOT.H;

                    // 1. Move pointer over unwatched peak U1 -> sets HUD_HOVER and steals a callout slot
                    var uPeak = null;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:bb:00:99") { uPeak = window.HUD_PEAKS[i]; break; }
                    }
                    sc.dispatchEvent(new MouseEvent("mousemove", {
                        clientX: r.left + uPeak.x * scaleX,
                        clientY: r.top + (window.HUD_SCOPE_PLOT.SH * 0.5) * scaleY,
                        bubbles: true
                    }));
                    window.hudScopeLoop();
                    var whileHoveredU1 = {
                        hover: window.HUD_HOVER,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        cycleKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.cycleKeys.slice() : null
                    };

                    // 2. Move pointer directly onto +N LOCK pill -> must clear HUD_HOVER immediately
                    var p = window.HUD_OVERFLOW_PILL;
                    var pillCssX = r.left + ((p.x + p.w * 0.5) * scaleX);
                    var pillCssY = r.top + ((p.y + p.h * 0.5) * scaleY);
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: pillCssX, clientY: pillCssY, bubbles: true }));
                    window.hudScopeLoop();
                    var afterPillHover = {
                        hover: window.HUD_HOVER,
                        cursor: sc.style.cursor,
                        hiCount: document.querySelectorAll("#cb .row.hi").length,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        cycleKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.cycleKeys.slice() : null
                    };

                    // 3. Click 1 and Click 2 on pill -> must pin W3 (1/2) then W4 (2/2) without skipping W3
                    function clickPill() {
                        var p2 = window.HUD_OVERFLOW_PILL;
                        var cx = r.left + ((p2.x + p2.w * 0.5) * scaleX);
                        var cy = r.top + ((p2.y + p2.h * 0.5) * scaleY);
                        sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                        window.hudScopeLoop();
                        return {
                            pinned: window.HUD_PINNED_LOCK,
                            hover: window.HUD_HOVER,
                            pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                        };
                    }
                    var click1 = clickPill();
                    var click2 = clickPill();

                    // 4. Re-hovering the pill while W4 is pinned must NOT disturb HUD_PINNED_LOCK
                    var p3 = window.HUD_OVERFLOW_PILL;
                    sc.dispatchEvent(new MouseEvent("mousemove", {
                        clientX: r.left + ((p3.x + p3.w * 0.5) * scaleX),
                        clientY: r.top + ((p3.y + p3.h * 0.5) * scaleY),
                        bubbles: true
                    }));
                    window.hudScopeLoop();
                    var hoverPillWhilePinned = {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };

                    return {
                        whileHoveredU1: whileHoveredU1,
                        afterPillHover: afterPillHover,
                        click1: click1,
                        click2: click2,
                        hoverPillWhilePinned: hoverPillWhilePinned
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["whileHoveredU1"]["hover"], "w:aa:bb:cc:bb:00:99")
            self.assertEqual(res["whileHoveredU1"]["pillLabel"], "+3 LOCK")

            self.assertIsNone(res["afterPillHover"]["hover"])
            self.assertEqual(res["afterPillHover"]["cursor"], "pointer")
            self.assertEqual(res["afterPillHover"]["hiCount"], 0)
            self.assertEqual(res["afterPillHover"]["pillLabel"], "+2 LOCK")
            self.assertEqual(
                res["afterPillHover"]["cycleKeys"],
                ["w:aa:bb:cc:bb:00:03", "w:aa:bb:cc:bb:00:04"],
            )

            self.assertEqual(res["click1"]["pinned"], "w:aa:bb:cc:bb:00:03")
            self.assertEqual(res["click1"]["pillLabel"], "+2 LOCK \u00b7 1/2")
            self.assertEqual(res["click2"]["pinned"], "w:aa:bb:cc:bb:00:04")
            self.assertEqual(res["click2"]["pillLabel"], "+2 LOCK \u00b7 2/2")

            self.assertEqual(res["hoverPillWhilePinned"]["pinned"], "w:aa:bb:cc:bb:00:04")
            self.assertIsNone(res["hoverPillWhilePinned"]["hover"])
            self.assertEqual(res["hoverPillWhilePinned"]["pillLabel"], "+2 LOCK \u00b7 2/2")
        finally:
            ctx.close()

    def test_pinned_lock_renders_waterfall_highlight_band_and_dashed_cursor(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 412, "height": 800})
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var orig = {
                        fillRect: sctx.fillRect,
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
                        var wifi = [
                            { bssid: "aa:bb:cc:cc:00:01", ssid: "PIN_W1", mhz: 2412, chan: 1, rssi: -25, first: simNow / 1000 - 60, last: simNow / 1000 },
                            { bssid: "aa:bb:cc:cc:00:02", ssid: "PIN_W2", mhz: 2462, chan: 11, rssi: -35, first: simNow / 1000 - 60, last: simNow / 1000 },
                            { bssid: "aa:bb:cc:cc:00:03", ssid: "PIN_W3", mhz: 5180, chan: 36, rssi: -45, first: simNow / 1000 - 60, last: simNow / 1000 }
                        ];
                        window.WATCH = {
                            "w:aa:bb:cc:cc:00:01": 1,
                            "w:aa:bb:cc:cc:00:02": 1,
                            "w:aa:bb:cc:cc:00:03": 1
                        };
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        window.HUD_OVERFLOW_CURSOR = -1;
                        window.HISTS = {};
                        window.M = {
                            ts: simNow / 1000,
                            state: { lte_cells: [] },
                            watchdog: { alerts: [] },
                            wifi: wifi,
                            cells: []
                        };
                        window.render();
                        window.hudScopeLoop();

                        // Paint persistent watched rails into HUD_WF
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
                            if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:cc:00:03") {
                                targetPeak = window.HUD_PEAKS[i];
                                break;
                            }
                        }

                        function tracePinnedState(pinKey) {
                            var wfBands = [];
                            var wfCrosshairs = [];
                            var curPath = [];
                            var curDash = [];

                            window.HUD_HOVER = null;
                            window.HUD_PINNED_LOCK = pinKey;

                            sctx.fillRect = function(x, y, w, h) {
                                var fs = String(this.fillStyle).toLowerCase().replace(/\\s+/g, "");
                                if (fs === "rgba(45,204,211,0.18)" && y >= window.HUD_SCOPE_PLOT.SH) {
                                    wfBands.push({ x: x, y: y, w: w, h: h });
                                }
                                return orig.fillRect.apply(this, arguments);
                            };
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
                            sctx.stroke = function() {
                                var st = String(this.strokeStyle).toLowerCase();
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
                                sctx.fillRect = orig.fillRect;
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
                                wfBands: wfBands,
                                wfCrosshairs: wfCrosshairs,
                                mainWfPx: [wfPx[0], wfPx[1], wfPx[2]],
                                bufCenterPx: [bufCenterPx[0], bufCenterPx[1], bufCenterPx[2]]
                            };
                        }

                        var unpinned = tracePinnedState(null);
                        var pinned = tracePinnedState("w:aa:bb:cc:cc:00:03");
                        var cleared = tracePinnedState(null);

                        return {
                            unpinned: unpinned,
                            pinned: pinned,
                            cleared: cleared
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            self.assertEqual(len(res["unpinned"]["wfBands"]), 0)
            self.assertEqual(len(res["unpinned"]["wfCrosshairs"]), 0)
            self.assertEqual(res["unpinned"]["mainWfPx"], [0, 0, 0])

            # Pinned lock with HUD_HOVER===null paints cyan highlight band and dashed cursor on waterfall
            self.assertEqual(len(res["pinned"]["wfBands"]), 1)
            self.assertEqual(len(res["pinned"]["wfCrosshairs"]), 1)
            self.assertEqual(res["pinned"]["wfCrosshairs"][0]["dash"], [5, 3])
            self.assertGreater(res["pinned"]["mainWfPx"][1], 30)
            self.assertGreater(res["pinned"]["mainWfPx"][2], 30)
            # Persistent HUD_WF buffer center gap remains pure black
            self.assertEqual(res["pinned"]["bufCenterPx"], [0, 0, 0])

            # Unpinning restores clean waterfall state
            self.assertEqual(len(res["cleared"]["wfBands"]), 0)
            self.assertEqual(len(res["cleared"]["wfCrosshairs"]), 0)
            self.assertEqual(res["cleared"]["mainWfPx"], [0, 0, 0])
        finally:
            ctx.close()

    def test_pinned_lock_clears_when_resize_ends_overflow_and_preserves_active_hover(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 390, "height": 844})
        try:
            pinned = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var wifi = [
                        { bssid: "aa:bb:cc:d1:00:01", ssid: "RSZ_W1", mhz: 2412, chan: 1, rssi: -25, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:d1:00:02", ssid: "RSZ_W2", mhz: 2462, chan: 11, rssi: -32, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:d1:00:03", ssid: "RSZ_W3", mhz: 5180, chan: 36, rssi: -40, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:d1:00:04", ssid: "RSZ_W4", mhz: 5745, chan: 149, rssi: -48, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: wifi,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                    var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                    sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var j = 0; j < rows.length; j++) hi.push(rows[j].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        cursor: window.HUD_OVERFLOW_CURSOR,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        hi: hi
                    };
                }"""
            )
            page.wait_for_timeout(300)
            rig_before = page.evaluate(
                """() => ({
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertEqual(pinned["pinned"], "w:aa:bb:cc:d1:00:03")
            self.assertEqual(pinned["cursor"], 0)
            self.assertEqual(pinned["pillLabel"], "+2 LOCK \u00b7 1/2")
            self.assertEqual(pinned["hi"], ["w:aa:bb:cc:d1:00:03"])
            self.assertEqual(rig_before["opFocus"], "RSZ_W3")
            self.assertEqual(rig_before["opState"], "TARGET LOCK")

            # Resize from 390x844 to 960x600 (even in sleep mode, single frame must clear pin + reticle + crosshair)
            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(250)
            after_resize = page.evaluate(
                """() => {
                    if (typeof window.syncViewCanvases === "function") window.syncViewCanvases("hud", false);
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var orig = {
                        arc: sctx.arc,
                        strokeRect: sctx.strokeRect,
                        stroke: sctx.stroke,
                        beginPath: sctx.beginPath,
                        moveTo: sctx.moveTo,
                        lineTo: sctx.lineTo
                    };
                    var rings = 0, cyanBorders = 0, wfCrosshairs = 0, curPath = [];
                    sctx.beginPath = function() { curPath = []; return orig.beginPath.apply(this, arguments); };
                    sctx.moveTo = function(x, y) { curPath.push([x, y]); return orig.moveTo.apply(this, arguments); };
                    sctx.lineTo = function(x, y) { curPath.push([x, y]); return orig.lineTo.apply(this, arguments); };
                    sctx.arc = function(x, y, r) { curPath.push(["arc", x, y, r]); return orig.arc.apply(this, arguments); };
                    sctx.strokeRect = function(x, y, w, h) {
                        if (String(this.strokeStyle).toLowerCase() === "#2dccd3" && h === 34) cyanBorders++;
                        return orig.strokeRect.apply(this, arguments);
                    };
                    sctx.stroke = function() {
                        var st = String(this.strokeStyle).toLowerCase();
                        if (curPath.length === 1 && curPath[0][0] === "arc" && st === "#2dccd3") rings++;
                        if (st === "#2dccd3" && curPath.length === 2 && curPath[0][1] >= window.HUD_SCOPE_PLOT.SH && curPath[1][1] >= window.HUD_SCOPE_PLOT.H - 1) wfCrosshairs++;
                        return orig.stroke.apply(this, arguments);
                    };
                    var prevScene = window.SCENE;
                    window.SCENE = "sleep";
                    window.HUD_SLEEP_DIRTY = true;
                    // Re-seed pin right before single sleep frame at wide viewport to prove one-frame clear
                    window.HUD_PINNED_LOCK = "w:aa:bb:cc:d1:00:03";
                    window.HUD_OVERFLOW_CURSOR = 0;
                    window.lastMsg = Date.now();
                    try {
                        window.hudScopeLoop();
                    } finally {
                        sctx.arc = orig.arc;
                        sctx.strokeRect = orig.strokeRect;
                        sctx.stroke = orig.stroke;
                        sctx.beginPath = orig.beginPath;
                        sctx.moveTo = orig.moveTo;
                        sctx.lineTo = orig.lineTo;
                        window.SCENE = prevScene;
                    }
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var j = 0; j < rows.length; j++) hi.push(rows[j].getAttribute("data-k"));
                    return {
                        plotW: window.HUD_SCOPE_PLOT.W,
                        pinned: window.HUD_PINNED_LOCK,
                        cursor: window.HUD_OVERFLOW_CURSOR,
                        pill: window.HUD_OVERFLOW_PILL,
                        hi: hi,
                        rings: rings,
                        cyanBorders: cyanBorders,
                        wfCrosshairs: wfCrosshairs
                    };
                }"""
            )
            page.wait_for_timeout(300)
            rig_after = page.evaluate(
                """() => ({
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertGreaterEqual(after_resize["plotW"], 760)
            self.assertIsNone(after_resize["pinned"])
            self.assertEqual(after_resize["cursor"], -1)
            self.assertIsNone(after_resize["pill"])
            self.assertEqual(after_resize["hi"], [])
            self.assertEqual(after_resize["rings"], 0)
            self.assertEqual(after_resize["cyanBorders"], 0)
            self.assertEqual(after_resize["wfCrosshairs"], 0)
            self.assertEqual(rig_after["opFocus"], "WIDEBAND SCAN")
            self.assertEqual(rig_after["opState"], "TRACKING 4")

            # Edge case: when HUD_HOVER is active while HUD_PINNED_LOCK clears, #cb .row.hi stays synced to HUD_HOVER
            hover_preserved = page.evaluate(
                """() => {
                    window.HUD_PINNED_LOCK = "w:aa:bb:cc:d1:00:03";
                    window.HUD_OVERFLOW_CURSOR = 0;
                    window.HUD_HOVER = "w:aa:bb:cc:d1:00:01";
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var j = 0; j < rows.length; j++) hi.push(rows[j].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        hover: window.HUD_HOVER,
                        hi: hi
                    };
                }"""
            )
            self.assertIsNone(hover_preserved["pinned"])
            self.assertEqual(hover_preserved["hover"], "w:aa:bb:cc:d1:00:01")
            self.assertEqual(hover_preserved["hi"], ["w:aa:bb:cc:d1:00:01"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_pinned_lock_clears_on_target_dropout_and_reoverflows_cleanly(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            step1 = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    var freqs = [2412, 2437, 2462, 5180, 5260, 5500, 5745, 5825];
                    var chans = [1, 6, 11, 36, 52, 100, 149, 165];
                    window._dropWifi = [];
                    var watch = {};
                    for (var i = 0; i < 8; i++) {
                        var bssid = "aa:bb:cc:d2:00:0" + (i + 1);
                        window._dropWifi.push({
                            bssid: bssid,
                            ssid: "DRP_W" + (i + 1),
                            mhz: freqs[i],
                            chan: chans[i],
                            rssi: -20 - i * 4,
                            first: nowSec - 60,
                            last: nowSec
                        });
                        watch["w:" + bssid] = 1;
                    }
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_OVERFLOW_CURSOR = -1;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: window._dropWifi.slice(),
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                    var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                    sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var j = 0; j < rows.length; j++) hi.push(rows[j].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null,
                        hi: hi
                    };
                }"""
            )
            page.wait_for_timeout(300)
            self.assertEqual(step1["pinned"], "w:aa:bb:cc:d2:00:07")
            self.assertEqual(step1["pillLabel"], "+2 LOCK \u00b7 1/2")
            self.assertEqual(step1["hi"], ["w:aa:bb:cc:d2:00:07"])

            # Drop from 8 to 6 watched targets while keeping the pinned target (DRP_W7) present
            step2 = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.lastMsg = Date.now();
                    var six = [
                        window._dropWifi[0],
                        window._dropWifi[1],
                        window._dropWifi[2],
                        window._dropWifi[3],
                        window._dropWifi[4],
                        window._dropWifi[6]
                    ];
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: six,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var j = 0; j < rows.length; j++) hi.push(rows[j].getAttribute("data-k"));
                    return {
                        pinned: window.HUD_PINNED_LOCK,
                        cursor: window.HUD_OVERFLOW_CURSOR,
                        pill: window.HUD_OVERFLOW_PILL,
                        hi: hi
                    };
                }"""
            )
            page.wait_for_timeout(300)
            rig_after_drop = page.evaluate(
                """() => ({
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertIsNone(step2["pinned"])
            self.assertEqual(step2["cursor"], -1)
            self.assertIsNone(step2["pill"])
            self.assertEqual(step2["hi"], [])
            self.assertEqual(rig_after_drop["opFocus"], "WIDEBAND SCAN")
            self.assertEqual(rig_after_drop["opState"], "TRACKING 6")

            # Re-overflow from 6 to 7 watched targets: pill must appear clean with no stale pin
            step3 = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.lastMsg = Date.now();
                    var seven = [
                        window._dropWifi[0],
                        window._dropWifi[1],
                        window._dropWifi[2],
                        window._dropWifi[3],
                        window._dropWifi[4],
                        window._dropWifi[6],
                        window._dropWifi[7]
                    ];
                    window.M = {
                        ts: nowSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: seven,
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    var beforeClick = {
                        pinned: window.HUD_PINNED_LOCK,
                        cursor: window.HUD_OVERFLOW_CURSOR,
                        pillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };
                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_OVERFLOW_PILL;
                    var cx = r.left + ((p.x + p.w * 0.5) * (r.width / window.HUD_SCOPE_PLOT.W));
                    var cy = r.top + ((p.y + p.h * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H));
                    sc.dispatchEvent(new MouseEvent("click", { clientX: cx, clientY: cy, bubbles: true }));
                    window.hudScopeLoop();
                    return {
                        beforeClick: beforeClick,
                        afterClickPinned: window.HUD_PINNED_LOCK,
                        afterClickPillLabel: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.label : null
                    };
                }"""
            )
            self.assertIsNone(step3["beforeClick"]["pinned"])
            self.assertEqual(step3["beforeClick"]["cursor"], -1)
            self.assertEqual(step3["beforeClick"]["pillLabel"], "+1 LOCK")
            self.assertEqual(step3["afterClickPinned"], "w:aa:bb:cc:d2:00:08")
            self.assertEqual(step3["afterClickPillLabel"], "+1 LOCK \u00b7 1/1")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_unplotted_wifi_null_rssi_and_lte_null_earfcn_pruned_and_guarded(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            contact_requests = []
            page.on(
                "request",
                lambda req: contact_requests.append(req.url)
                if "/api/contact" in req.url
                else None,
            )

            # 1. Seed plotted Wi-Fi, plotted LTE cell, and anchor Wi-Fi; hover Wi-Fi then transition rssi -> null
            page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.WATCH = {
                        "w:aa:bb:cc:d3:00:01": 1,
                        "c:301": 1
                    };
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HISTS = {};
                    window.M = {
                        ts: nowSec,
                        state: {
                            lte_cells: [
                                { pci: 301, earfcn: 5230, rsrp: -82, t: nowSec, src: "diag" }
                            ]
                        },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:d3:00:01", ssid: "NULL_RSSI_AP", mhz: 2437, chan: 6, rssi: -42, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:d3:00:02", ssid: "ANCHOR_AP", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    var row = document.querySelector('#cb .row[data-k="w:aa:bb:cc:d3:00:01"]');
                    row.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                    window.hudScopeLoop();
                }"""
            )
            page.wait_for_timeout(300)
            before_null = page.evaluate(
                """() => ({
                    hover: window.HUD_HOVER,
                    hasWifi: window.hudHasContact("w:aa:bb:cc:d3:00:01"),
                    hasLte: window.hudHasContact("c:301"),
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertEqual(before_null["hover"], "w:aa:bb:cc:d3:00:01")
            self.assertTrue(before_null["hasWifi"])
            self.assertTrue(before_null["hasLte"])
            self.assertEqual(before_null["opFocus"], "NULL_RSSI_AP")
            self.assertEqual(before_null["opState"], "TARGET LOCK")

            # Transition Wi-Fi rssi -> null and LTE earfcn -> null while pinning LTE
            after_null = page.evaluate(
                """() => {
                    var nowSec = Date.now() / 1000;
                    window.lastMsg = Date.now();
                    window.HUD_PINNED_LOCK = "c:301";
                    window.M = {
                        ts: nowSec,
                        state: {
                            lte_cells: [
                                { pci: 301, earfcn: null, rsrp: -82, t: nowSec, src: "diag" }
                            ]
                        },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:bb:cc:d3:00:01", ssid: "NULL_RSSI_AP", mhz: 2437, chan: 6, rssi: null, first: nowSec - 60, last: nowSec },
                            { bssid: "aa:bb:cc:d3:00:02", ssid: "ANCHOR_AP", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        hover: window.HUD_HOVER,
                        pinned: window.HUD_PINNED_LOCK,
                        hasWifi: window.hudHasContact("w:aa:bb:cc:d3:00:01"),
                        hasLte: window.hudHasContact("c:301"),
                        hasAnchor: window.hudHasContact("w:aa:bb:cc:d3:00:02"),
                        peakKeys: window.HUD_PEAKS.map(function(p) { return p.c.skey; }),
                        hi: hi
                    };
                }"""
            )
            page.wait_for_timeout(300)
            rig_after_null = page.evaluate(
                """() => ({
                    opFocus: document.getElementById("opFocus").textContent,
                    opState: document.getElementById("opState").textContent
                })"""
            )
            self.assertIsNone(after_null["hover"])
            self.assertIsNone(after_null["pinned"])
            self.assertFalse(after_null["hasWifi"])
            self.assertFalse(after_null["hasLte"])
            self.assertTrue(after_null["hasAnchor"])
            self.assertEqual(after_null["peakKeys"], ["w:aa:bb:cc:d3:00:02"])
            self.assertEqual(after_null["hi"], [])
            self.assertEqual(rig_after_null["opFocus"], "WIDEBAND SCAN")
            self.assertNotEqual(rig_after_null["opState"], "TARGET LOCK")

            # 2. Hovering an unplotted row in #cb must clear active HUD_HOVER instead of focusing it
            cb_guard = page.evaluate(
                """() => {
                    var anchorRow = document.querySelector('#cb .row[data-k="w:aa:bb:cc:d3:00:02"]');
                    var wifiNullRow = document.querySelector('#cb .row[data-k="w:aa:bb:cc:d3:00:01"]');
                    var lteNullRow = document.querySelector('#cb .row[data-k="c:301"]');

                    anchorRow.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                    var afterAnchor = window.HUD_HOVER;

                    wifiNullRow.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                    var afterWifiNull = {
                        hover: window.HUD_HOVER,
                        hiCount: document.querySelectorAll("#cb .row.hi").length
                    };

                    anchorRow.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                    lteNullRow.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                    var afterLteNull = {
                        hover: window.HUD_HOVER,
                        hiCount: document.querySelectorAll("#cb .row.hi").length
                    };
                    return {
                        afterAnchor: afterAnchor,
                        afterWifiNull: afterWifiNull,
                        afterLteNull: afterLteNull
                    };
                }"""
            )
            self.assertEqual(cb_guard["afterAnchor"], "w:aa:bb:cc:d3:00:02")
            self.assertIsNone(cb_guard["afterWifiNull"]["hover"])
            self.assertEqual(cb_guard["afterWifiNull"]["hiCount"], 0)
            self.assertIsNone(cb_guard["afterLteNull"]["hover"])
            self.assertEqual(cb_guard["afterLteNull"]["hiCount"], 0)

            # 3. Pressing Enter with forcibly set unplotted HUD_HOVER or HUD_PINNED_LOCK must not openDrawer
            #    and must prune focus + immediately schedule Operator Rig reset
            for label, field_name, target_key in (
                ("wifi_null_rssi", "HUD_HOVER", "w:aa:bb:cc:d3:00:01"),
                ("lte_null_earfcn", "HUD_PINNED_LOCK", "c:301"),
            ):
                with self.subTest(unplotted_enter=label):
                    page.evaluate(
                        """(args) => {
                            window._testOpenDrawerCalls = [];
                            window._origOpenDrawer = window.openDrawer;
                            window.openDrawer = function(k) {
                                window._testOpenDrawerCalls.push(k);
                                return window._origOpenDrawer.apply(this, arguments);
                            };
                            window._testOpSchedCalls = 0;
                            window._origOpSched = window._opSchedule;
                            window._opSchedule = function() {
                                window._testOpSchedCalls++;
                                return window._origOpSched.apply(this, arguments);
                            };
                            window.HUD_HOVER = null;
                            window.HUD_PINNED_LOCK = null;
                            window[args.field] = args.key;
                            window.lastMsg = Date.now();
                            document.getElementById("hudScopeC").focus();
                        }""",
                        {"field": field_name, "key": target_key},
                    )
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(300)
                    res_enter = page.evaluate(
                        """() => {
                            window.openDrawer = window._origOpenDrawer;
                            window._opSchedule = window._origOpSched;
                            return {
                                hover: window.HUD_HOVER,
                                pinned: window.HUD_PINNED_LOCK,
                                openCalls: window._testOpenDrawerCalls,
                                opSchedCalls: window._testOpSchedCalls,
                                drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                                opFocus: document.getElementById("opFocus").textContent,
                                opState: document.getElementById("opState").textContent
                            };
                        }"""
                    )
                    self.assertIsNone(res_enter["hover"])
                    self.assertIsNone(res_enter["pinned"])
                    self.assertEqual(res_enter["openCalls"], [])
                    self.assertGreaterEqual(res_enter["opSchedCalls"], 1)
                    self.assertEqual(res_enter["drawerDisplay"], "none")
                    self.assertEqual(res_enter["opFocus"], "WIDEBAND SCAN")
                    self.assertNotEqual(res_enter["opState"], "TARGET LOCK")

            self.assertEqual(contact_requests, [])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_hud_scope_drawer_lifecycle_restores_selection_and_handles_stale_or_failed(self):
        ctx, page, errors = self._open_hud_page()
        try:
            fail_mode = {"fail": False}

            def _contact_route(route):
                if fail_mode["fail"]:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"error": "injected failure"}),
                    )
                    return
                qs = route.request.url.split("key=", 1)
                key = qs[1].split("&", 1)[0].replace("%3A", ":").replace("%3a", ":") if len(qs) > 1 else "w:aa:00:00:00:00:01"
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "key": key,
                        "facts": {"ssid": "TEST-AP", "bssid": key[2:] if key.startswith("w:") else key, "mhz": 2437, "rssi": -50},
                        "watch": False,
                        "note": "",
                        "active_days_7d": 1,
                        "hist": [],
                    }),
                )

            page.route("**/api/contact*", _contact_route)

            expected_x_order = page.evaluate(
                """() => {
                    var simNow = 1766000000000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = simNow;
                    window.WATCH = {};
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;
                    window.HISTS = {};
                    window.M = {
                        ts: simNow / 1000,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [
                            { bssid: "aa:10:00:00:00:01", ssid: "PEAK-A", mhz: 2412, chan: 1, rssi: -60, first: simNow / 1000 - 60, last: simNow / 1000 },
                            { bssid: "aa:10:00:00:00:02", ssid: "PEAK-B", mhz: 2437, chan: 6, rssi: -52, first: simNow / 1000 - 60, last: simNow / 1000 },
                            { bssid: "aa:10:00:00:00:03", ssid: "PEAK-C", mhz: 5180, chan: 36, rssi: -45, first: simNow / 1000 - 60, last: simNow / 1000 }
                        ],
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();
                    document.getElementById("hudScopeC").focus();
                    return window.HUD_PEAKS.slice().sort(function(a, b) { return a.x - b.x; }).map(function(p) { return p.c.skey; });
                }"""
            )
            self.assertEqual(
                expected_x_order,
                ["w:aa:10:00:00:00:01", "w:aa:10:00:00:00:02", "w:aa:10:00:00:00:03"],
            )

            # Step to index 1 (PEAK-B), open drawer with Enter, verify HUD_HOVER cleared while open
            page.keyboard.press("ArrowRight")
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.evaluate("() => window.HUD_HOVER"), expected_x_order[1])
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)
            while_open = page.evaluate(
                """() => ({
                    display: window.getComputedStyle(document.getElementById("drawer")).display,
                    drawk: window.DRAWK,
                    hover: window.HUD_HOVER,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(while_open["display"], "block")
            self.assertEqual(while_open["drawk"], expected_x_order[1])
            self.assertIsNone(while_open["hover"])
            self.assertEqual(while_open["activeId"], "drawer")

            # Escape closes drawer, restores focus + HUD_HOVER + #cb .row.hi, and next ArrowRight advances to index 2
            page.keyboard.press("Escape")
            after_close = page.evaluate(
                """() => {
                    var hi = [];
                    var rows = document.querySelectorAll("#cb .row.hi");
                    for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                    return {
                        display: window.getComputedStyle(document.getElementById("drawer")).display,
                        activeId: document.activeElement ? document.activeElement.id : null,
                        hover: window.HUD_HOVER,
                        hi: hi
                    };
                }"""
            )
            self.assertEqual(after_close["display"], "none")
            self.assertEqual(after_close["activeId"], "hudScopeC")
            self.assertEqual(after_close["hover"], expected_x_order[1])
            self.assertEqual(after_close["hi"], [expected_x_order[1]])

            page.keyboard.press("ArrowRight")
            self.assertEqual(page.evaluate("() => window.HUD_HOVER"), expected_x_order[2])

            # Stale target disappearance while #drawer is open: focus returns to #hudScopeC without stale reticle
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate("() => window.DRAWK"), expected_x_order[2])
            page.evaluate(
                """() => {
                    window.M.wifi = window.M.wifi.filter(function(w) { return w.bssid !== "aa:10:00:00:00:03"; });
                    window.render();
                    window.hudScopeLoop();
                }"""
            )
            page.keyboard.press("Escape")
            after_stale = page.evaluate(
                """() => ({
                    activeId: document.activeElement ? document.activeElement.id : null,
                    hover: window.HUD_HOVER,
                    hiCount: document.querySelectorAll("#cb .row.hi").length
                })"""
            )
            self.assertEqual(after_stale["activeId"], "hudScopeC")
            self.assertIsNone(after_stale["hover"])
            self.assertEqual(after_stale["hiCount"], 0)

            # failDrawer restores HUD_HOVER when /api/contact fails and focus stays on #hudScopeC
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.evaluate("() => window.HUD_HOVER"), expected_x_order[0])
            fail_mode["fail"] = True
            page.keyboard.press("Enter")
            page.wait_for_timeout(120)
            after_fail = page.evaluate(
                """() => ({
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                    activeId: document.activeElement ? document.activeElement.id : null,
                    hover: window.HUD_HOVER
                })"""
            )
            self.assertEqual(after_fail["drawerDisplay"], "none")
            self.assertEqual(after_fail["activeId"], "hudScopeC")
            self.assertEqual(after_fail["hover"], expected_x_order[0])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_hud_scope_lock_callout_fallback_for_empty_null_and_hidden_ids(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var simNow = 1766000000000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = simNow;
                    window.WATCH = {};
                    window.HUD_PINNED_LOCK = null;
                    window.HUD_CONS = [
                        { skey: "w:aa:bb:cc:11:22:33", id: "", id2: "aa:bb:cc:11:22:33", type: "WIFI BSS", mhz: 2412, freq: "2412 MHz ch1", sig: -42 },
                        { skey: "w:null-id-node", id: null, id2: "", type: "WIFI BSS", mhz: 2437, freq: "2437 MHz ch6", sig: -46 },
                        { skey: "w:de:ad:be:ef:00:01", id: "<hidden>", id2: "de:ad:be:ef:00:01", type: "WIFI BSS", mhz: 5180, freq: "5.18 GHz ch36", sig: -50 }
                    ];
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var origFillText = sctx.fillText;
                    var captured = {};
                    var keys = ["w:aa:bb:cc:11:22:33", "w:null-id-node", "w:de:ad:be:ef:00:01"];
                    try {
                        for (var i = 0; i < keys.length; i++) {
                            var locks = [];
                            sctx.fillText = function(txt) {
                                var s = String(txt);
                                if (s.indexOf("[LOCK] ") === 0) locks.push(s);
                                return origFillText.apply(this, arguments);
                            };
                            window.HUD_HOVER = keys[i];
                            window.hudScopeLoop();
                            captured[keys[i]] = locks;
                        }
                    } finally {
                        sctx.fillText = origFillText;
                    }
                    return captured;
                }"""
            )
            self.assertEqual(res["w:aa:bb:cc:11:22:33"], ["[LOCK] 11:22:33"])
            self.assertEqual(res["w:null-id-node"], ["[LOCK] null-id-nod"])
            self.assertEqual(res["w:de:ad:be:ef:00:01"], ["[LOCK] EF:00:01"])
            for k, locks in res.items():
                self.assertTrue(locks, f"Expected [LOCK] callout for {k}")
                for lbl in locks:
                    self.assertTrue(lbl[len("[LOCK] "):].strip(), f"Empty [LOCK] suffix for {k}: {lbl!r}")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
