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
            "function hudHasContact(k)"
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
                        { bssid: "aa:bb:cc:99:00:04", ssid: "LOCK_04", mhz: 5180, chan: 36, rssi: -55, first: nowSec - 60, last: nowSec }
                    ];
                    var watch = {};
                    for (var i = 0; i < wifi.length; i++) watch["w:" + wifi[i].bssid] = 1;
                    window.WATCH = watch;
                    window.HUD_HOVER = null;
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
                    var cssX = r.left + ((p.x + p.w * 0.5) * (r.width / logW));
                    var cssY = r.top + ((p.y + p.h * 0.5) * (r.height / logH));
                    var aboveY = r.top + (p.y * (r.height / logH)) - 1;
                    var belowY = r.top + ((p.y + p.h) * (r.height / logH)) + 2;

                    // Pointer move over pill should set pointer cursor without clobbering hover
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: cssX, clientY: cssY, bubbles: true }));
                    var pillCursor = sc.style.cursor;
                    var hoverAfterMove = window.HUD_HOVER;

                    return {
                        pill: { x: p.x, y: p.y, w: p.w, h: p.h, keys: p.keys.slice() },
                        cssX: cssX,
                        cssY: cssY,
                        aboveY: aboveY,
                        belowY: belowY,
                        pillCursor: pillCursor,
                        hoverAfterMove: hoverAfterMove
                    };
                }"""
            )
            self.assertEqual(setup["pill"]["y"], 1)
            self.assertEqual(setup["pill"]["h"], 24)
            self.assertGreater(setup["pill"]["w"], 0)
            self.assertGreaterEqual(len(setup["pill"]["keys"]), 2)
            first_overflow = setup["pill"]["keys"][0]
            self.assertIn(
                first_overflow,
                ("w:aa:bb:cc:99:00:02", "w:aa:bb:cc:99:00:03", "w:aa:bb:cc:99:00:04"),
            )
            self.assertEqual(setup["pillCursor"], "pointer")
            self.assertIsNone(setup["hoverAfterMove"])

            # 4 consecutive clicks on +N LOCK cycle deterministically across all
            # unboxed watched targets (LOCK_03 -> LOCK_04 -> displaced LOCK_02)
            # before wrapping back to LOCK_03 without oscillating.
            expected_cycle = [
                "w:aa:bb:cc:99:00:03",
                "w:aa:bb:cc:99:00:04",
                "w:aa:bb:cc:99:00:02",
                "w:aa:bb:cc:99:00:03",
            ]
            self.assertEqual(first_overflow, expected_cycle[0])
            click_results = []
            for expected_key in expected_cycle:
                res = page.evaluate(
                    """(pt) => {
                        var sc = document.getElementById("hudScopeC");
                        sc.dispatchEvent(new MouseEvent("click", { clientX: pt.x, clientY: pt.y, bubbles: true }));
                        window.hudScopeLoop();
                        var hi = [];
                        var rows = document.querySelectorAll("#cb .row.hi");
                        for (var i = 0; i < rows.length; i++) hi.push(rows[i].getAttribute("data-k"));
                        return {
                            hover: window.HUD_HOVER,
                            last: window.HUD_OVERFLOW_LAST,
                            hi: hi,
                            nextKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.keys.slice() : null,
                            watchedKeys: window.HUD_OVERFLOW_PILL && window.HUD_OVERFLOW_PILL.watchedKeys
                                ? window.HUD_OVERFLOW_PILL.watchedKeys.slice()
                                : null,
                            drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                        };
                    }""",
                    {"x": setup["cssX"], "y": setup["cssY"]},
                )
                self.assertEqual(res["hover"], expected_key)
                self.assertEqual(res["last"], expected_key)
                self.assertEqual(res["hi"], [expected_key])
                self.assertEqual(res["drawerDisplay"], "none")
                self.assertIsNotNone(res["nextKeys"])
                self.assertNotIn(expected_key, res["nextKeys"])
                self.assertEqual(
                    res["watchedKeys"],
                    [
                        "w:aa:bb:cc:99:00:01",
                        "w:aa:bb:cc:99:00:02",
                        "w:aa:bb:cc:99:00:03",
                        "w:aa:bb:cc:99:00:04",
                    ],
                )
                click_results.append(res)

            # Near-miss tap 1 CSS px above visual pill still cycles overflow contacts without opening #drawer
            click_above = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    sc.dispatchEvent(new MouseEvent("click", { clientX: pt.x, clientY: pt.y, bubbles: true }));
                    window.hudScopeLoop();
                    return {
                        hover: window.HUD_HOVER,
                        last: window.HUD_OVERFLOW_LAST,
                        nextKeys: window.HUD_OVERFLOW_PILL ? window.HUD_OVERFLOW_PILL.keys.slice() : null,
                        drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                    };
                }""",
                {"x": setup["cssX"], "y": setup["aboveY"]},
            )
            self.assertEqual(click_above["hover"], "w:aa:bb:cc:99:00:04")
            self.assertEqual(click_above["last"], "w:aa:bb:cc:99:00:04")
            self.assertEqual(click_above["drawerDisplay"], "none")
            self.assertIsNotNone(click_above["nextKeys"])

            # Near-miss tap 2 CSS px below visual pill still cycles overflow contacts without opening #drawer
            click_below = page.evaluate(
                """(pt) => {
                    var sc = document.getElementById("hudScopeC");
                    sc.dispatchEvent(new MouseEvent("click", { clientX: pt.x, clientY: pt.y, bubbles: true }));
                    window.hudScopeLoop();
                    return {
                        hover: window.HUD_HOVER,
                        last: window.HUD_OVERFLOW_LAST,
                        drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display
                    };
                }""",
                {"x": setup["cssX"], "y": setup["belowY"]},
            )
            self.assertEqual(click_below["hover"], "w:aa:bb:cc:99:00:02")
            self.assertEqual(click_below["last"], "w:aa:bb:cc:99:00:02")
            self.assertEqual(click_below["drawerDisplay"], "none")

            # Sleep mode (SCENE="sleep") multi-click cycling visits every overflow target
            sleep_cycle = page.evaluate(
                """(pt) => {
                    window.SCENE = "sleep";
                    window.HUD_HOVER = null;
                    window.HUD_OVERFLOW_LAST = null;
                    window.hudScopeLoop();
                    var sc = document.getElementById("hudScopeC");
                    var visited = [];
                    for (var step = 0; step < 4; step++) {
                        sc.dispatchEvent(new MouseEvent("click", { clientX: pt.x, clientY: pt.y, bubbles: true }));
                        window.hudScopeLoop();
                        visited.push(window.HUD_HOVER);
                    }
                    window.SCENE = "live";
                    return visited;
                }""",
                {"x": setup["cssX"], "y": setup["cssY"]},
            )
            self.assertEqual(sleep_cycle, expected_cycle)

            # Dropping watched count to <= maxLbl clears HUD_OVERFLOW_PILL and HUD_OVERFLOW_LAST to null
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
                        last: window.HUD_OVERFLOW_LAST,
                        hover: window.HUD_HOVER
                    };
                }"""
            )
            self.assertIsNone(cleared["pill"])
            self.assertIsNone(cleared["last"])
            # Previously hovered LOCK_03 vanished and was pruned
            self.assertIsNone(cleared["hover"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
