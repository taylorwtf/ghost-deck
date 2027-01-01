"""Regression tests for #hudScopeC 2D crosshair reticle, live readout chip, touch scrubbing, swipe exclusion, sweep layering, and distinct hover vs. lock styling."""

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


class TestHudScopeCrosshairAndTouchStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.swipe_body = _extract_function_body(cls.html, "function isSwipeExcludedTarget(el)")
        hit_start = cls.html.index('(function(){var sc=$("hudScopeC");')
        hit_end = cls.html.index("function chirp(", hit_start)
        cls.interaction_block = cls.html[hit_start:hit_end]

    def test_swipe_exclusion_and_touch_listeners_present_and_es5(self):
        self.assertIn('cur.id==="hudScopeC"', self.swipe_body)
        self.assertIn("HUD_PTR=", self.html)
        for ev_name in ("touchstart", "touchmove", "touchend", "touchcancel"):
            self.assertIn(f'"{ev_name}"', self.interaction_block)

        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\.\.\.", "ES6 spread/rest"),
        ]
        for name, src in (
            ("isSwipeExcludedTarget", self.swipe_body),
            ("hudScopeLoop", self.hud_body),
            ("hudScopeC interaction block", self.interaction_block),
        ):
            for pat, desc in forbidden:
                self.assertIsNone(re.search(pat, src), f"Non-ES5 ({desc}) in {name}")

        combined = (
            "function isSwipeExcludedTarget(el)"
            + self.swipe_body
            + "\nfunction hudScopeLoop()"
            + self.hud_body
            + "\n"
            + self.interaction_block
        )
        res = _run_node(
            "new Function("
            + json.dumps(combined)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed:\n{proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeCrosshairAndTouchBrowser(unittest.TestCase):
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
        page.wait_for_timeout(300)
        return ctx, page, errors

    def _seed_scope_data(self, page):
        page.evaluate(
            """() => {
                var nowSec = Date.now() / 1000;
                window.VIEW = "hud";
                window.TM.on = false;
                window.TM.play = false;
                window.IS_CACHED = false;
                window.lastMsg = Date.now();
                window.WATCH = { "w:aa:bb:cc:11:00:01": 1 };
                window.HUD_HOVER = null;
                window.HUD_PINNED_LOCK = null;
                window.HUD_PTR = { x: 0, y: 0, active: false, touch: false };
                window.HISTS = {};
                window.M = {
                    ts: nowSec,
                    state: { lte_cells: [{ pci: 108, earfcn: 500, rsrp: -52, t: nowSec }] },
                    watchdog: { alerts: [] },
                    wifi: [
                        { bssid: "aa:bb:cc:11:00:01", ssid: "WATCH_AP", mhz: 2437, chan: 6, rssi: -38, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:11:00:02", ssid: "GUEST_5G", mhz: 5180, chan: 36, rssi: -54, first: nowSec - 60, last: nowSec }
                    ],
                    cells: []
                };
                window.render();
                window.hudScopeLoop();
            }"""
        )

    def test_crosshair_reticle_readout_bounds_and_idle_sweep_layering(self):
        ctx, page, errors = self._open_hud_page()
        try:
            self._seed_scope_data(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var plot = window.HUD_SCOPE_PLOT;
                    var r = sc.getBoundingClientRect();
                    var toClientX = function(lx) { return r.left + lx * (r.width / plot.W); };
                    var toClientY = function(ly) { return r.top + ly * (r.height / plot.H); };

                    function traceFrame() {
                        var orig = {
                            beginPath: sctx.beginPath,
                            moveTo: sctx.moveTo,
                            lineTo: sctx.lineTo,
                            stroke: sctx.stroke,
                            fillRect: sctx.fillRect,
                            fillText: sctx.fillText
                        };
                        var curPath = [];
                        var sweepLines = [];
                        var crosshairLines = [];
                        var readoutChips = [];
                        var topSweepChips = [];
                        var texts = [];
                        sctx.beginPath = function() { curPath = []; return orig.beginPath.apply(this, arguments); };
                        sctx.moveTo = function(x, y) { curPath.push([x, y]); return orig.moveTo.apply(this, arguments); };
                        sctx.lineTo = function(x, y) { curPath.push([x, y]); return orig.lineTo.apply(this, arguments); };
                        sctx.stroke = function() {
                            var st = String(this.strokeStyle).toLowerCase().replace(/\\s+/g, "");
                            if (curPath.length === 2) {
                                if (st === "rgba(45,204,211,0.34)") {
                                    sweepLines.push({ x0: curPath[0][0], y0: curPath[0][1], x1: curPath[1][0], y1: curPath[1][1] });
                                } else if (st === "rgba(45,204,211,0.55)") {
                                    crosshairLines.push({ x0: curPath[0][0], y0: curPath[0][1], x1: curPath[1][0], y1: curPath[1][1] });
                                }
                            }
                            return orig.stroke.apply(this, arguments);
                        };
                        sctx.fillRect = function(x, y, w, h) {
                            var fs = String(this.fillStyle).toLowerCase();
                            if (fs === "#0b1120") {
                                if (y === 10 && h === 15 && w === 84) {
                                    topSweepChips.push({ x: x, y: y, w: w, h: h });
                                } else if (h === 20 || h === 32) {
                                    readoutChips.push({ x: x, y: y, w: w, h: h });
                                }
                            }
                            return orig.fillRect.apply(this, arguments);
                        };
                        sctx.fillText = function(txt, x, y) {
                            texts.push({ text: String(txt), x: x, y: y });
                            return orig.fillText.apply(this, arguments);
                        };
                        try {
                            window.hudScopeLoop();
                        } finally {
                            sctx.beginPath = orig.beginPath;
                            sctx.moveTo = orig.moveTo;
                            sctx.lineTo = orig.lineTo;
                            sctx.stroke = orig.stroke;
                            sctx.fillRect = orig.fillRect;
                            sctx.fillText = orig.fillText;
                        }
                        return {
                            sweepLines: sweepLines,
                            crosshairLines: crosshairLines,
                            readoutChips: readoutChips,
                            topSweepChips: topSweepChips,
                            texts: texts,
                            ptr: { active: window.HUD_PTR.active, touch: window.HUD_PTR.touch, x: window.HUD_PTR.x, y: window.HUD_PTR.y },
                            hover: window.HUD_HOVER
                        };
                    }

                    // 1. Idle state: autonomous sweep starts >= 60 and ends <= SH-20
                    var idle = traceFrame();

                    // 2. Move mouse into 5 GHz empty band at mid-height (-60 dBm)
                    var emptyX = plot.pL + (plot.pR - plot.pL) * 0.88;
                    var midY = plot.baseNear - plot.peakH * 0.5;
                    sc.onmousemove({ clientX: toClientX(emptyX), clientY: toClientY(midY) });
                    var active5g = traceFrame();

                    // 3. Move mouse onto top ruler (my < 8) -> clears reticle and HUD_HOVER
                    sc.onmousemove({ clientX: toClientX(emptyX), clientY: toClientY(4) });
                    var onRuler = traceFrame();

                    // 4. Move mouse onto 2.4 GHz band then onto waterfall (my >= SH) -> clears reticle and HUD_HOVER
                    sc.onmousemove({ clientX: toClientX(plot.pL + (plot.pR - plot.pL) * 0.40), clientY: toClientY(midY) });
                    var active24g = traceFrame();
                    sc.onmousemove({ clientX: toClientX(plot.pL + (plot.pR - plot.pL) * 0.40), clientY: toClientY(plot.SH + 12) });
                    var onWaterfall = traceFrame();

                    // 5. Move mouse back inside plot then mouseleave -> clears reticle
                    sc.onmousemove({ clientX: toClientX(emptyX), clientY: toClientY(midY) });
                    sc.onmouseleave();
                    var afterLeave = traceFrame();

                    return {
                        plot: plot,
                        idle: idle,
                        active5g: active5g,
                        onRuler: onRuler,
                        active24g: active24g,
                        onWaterfall: onWaterfall,
                        afterLeave: afterLeave
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected errors: {errors}")

            plot = res["plot"]
            # Idle sweep stays strictly below y=60 and within clipBot
            self.assertEqual(len(res["idle"]["sweepLines"]), 1)
            self.assertEqual(len(res["idle"]["crosshairLines"]), 0)
            self.assertEqual(len(res["idle"]["readoutChips"]), 0)
            self.assertEqual(len(res["idle"]["topSweepChips"]), 1)
            sw = res["idle"]["sweepLines"][0]
            self.assertGreaterEqual(sw["y0"], 60)
            expected_clip_bot = min(plot["SH"] - 12, plot["baseNear"] + 2)
            self.assertLessEqual(sw["y1"], expected_clip_bot)

            # Active mouse inspection in 5 GHz empty band
            a5 = res["active5g"]
            self.assertTrue(a5["ptr"]["active"])
            self.assertFalse(a5["ptr"]["touch"])
            self.assertEqual(len(a5["sweepLines"]), 0, "Autonomous sweep must be suppressed during active inspection")
            self.assertEqual(len(a5["topSweepChips"]), 0)
            self.assertEqual(len(a5["crosshairLines"]), 2, "Expected vertical + horizontal crosshair hairlines")
            self.assertEqual(len(a5["readoutChips"]), 1)
            chip = a5["readoutChips"][0]
            self.assertGreaterEqual(chip["y"], 60)
            self.assertGreaterEqual(chip["x"], plot["pL"])
            self.assertLessEqual(chip["x"] + chip["w"], plot["pR"])
            chip_texts = [t["text"] for t in a5["texts"] if chip["x"] <= t["x"] <= chip["x"] + chip["w"] and chip["y"] <= t["y"] <= chip["y"] + chip["h"]]
            self.assertTrue(any("GHz" in t and "-60 dBm" in t for t in chip_texts), f"Expected GHz and -60 dBm in chip, got {chip_texts}")

            # 2.4 GHz readout shows MHz
            a24 = res["active24g"]
            self.assertTrue(a24["ptr"]["active"])
            self.assertEqual(len(a24["readoutChips"]), 1)
            chip24 = a24["readoutChips"][0]
            chip24_texts = [t["text"] for t in a24["texts"] if chip24["x"] <= t["x"] <= chip24["x"] + chip24["w"] and chip24["y"] <= t["y"] <= chip24["y"] + chip24["h"]]
            self.assertTrue(any("MHz" in t and "dBm" in t for t in chip24_texts), f"Expected MHz and dBm in chip, got {chip24_texts}")

            # Ruler, waterfall, and mouseleave all clear pointer state and restore idle sweep
            for label, st in (("ruler", res["onRuler"]), ("waterfall", res["onWaterfall"]), ("mouseleave", res["afterLeave"])):
                self.assertFalse(st["ptr"]["active"], f"Pointer should be inactive on {label}")
                self.assertIsNone(st["hover"], f"HUD_HOVER should be null on {label}")
                self.assertEqual(len(st["crosshairLines"]), 0, f"Crosshair should clear on {label}")
                self.assertEqual(len(st["readoutChips"]), 0, f"Readout chip should clear on {label}")
                self.assertEqual(len(st["sweepLines"]), 1, f"Idle sweep should return on {label}")
        finally:
            ctx.close()

    def test_distinct_unwatched_hover_vs_watched_lock_styling(self):
        ctx, page, errors = self._open_hud_page()
        try:
            self._seed_scope_data(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var plot = window.HUD_SCOPE_PLOT;
                    var r = sc.getBoundingClientRect();
                    var toClientX = function(lx) { return r.left + lx * (r.width / plot.W); };
                    var toClientY = function(ly) { return r.top + ly * (r.height / plot.H); };

                    var guestPk = null, watchPk = null;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:11:00:02") guestPk = window.HUD_PEAKS[i];
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:11:00:01") watchPk = window.HUD_PEAKS[i];
                    }

                    sc.onmousemove({ clientX: toClientX(guestPk.x), clientY: toClientY(guestPk.y) });

                    var orig = {
                        beginPath: sctx.beginPath,
                        moveTo: sctx.moveTo,
                        lineTo: sctx.lineTo,
                        arc: sctx.arc,
                        closePath: sctx.closePath,
                        fill: sctx.fill,
                        stroke: sctx.stroke,
                        fillRect: sctx.fillRect,
                        strokeRect: sctx.strokeRect,
                        fillText: sctx.fillText,
                        setLineDash: sctx.setLineDash
                    };
                    var curPath = [], curArc = null, curClosed = false, curDash = [];
                    var diamonds = [];
                    var rings = [];
                    var magentaBoxes = [];
                    var darkFocusedCyanBorders = [];
                    var magentaWfOps = [];
                    var texts = [];
                    var guestStemDash = null;

                    sctx.beginPath = function() { curPath = []; curArc = null; curClosed = false; return orig.beginPath.apply(this, arguments); };
                    sctx.moveTo = function(x, y) { curPath.push([x, y]); return orig.moveTo.apply(this, arguments); };
                    sctx.lineTo = function(x, y) { curPath.push([x, y]); return orig.lineTo.apply(this, arguments); };
                    sctx.arc = function(x, y, rad) { curArc = { x: x, y: y, r: rad }; return orig.arc.apply(this, arguments); };
                    sctx.closePath = function() { curClosed = true; return orig.closePath.apply(this, arguments); };
                    sctx.setLineDash = function(d) { curDash = Array.prototype.slice.call(d || []); return orig.setLineDash.apply(this, arguments); };
                    sctx.fill = function() {
                        var fl = String(this.fillStyle).toLowerCase();
                        if (fl === "#e21b79" && curClosed && curPath.length === 4) {
                            diamonds.push({ cx: (curPath[1][0] + curPath[3][0]) / 2, cy: (curPath[0][1] + curPath[2][1]) / 2 });
                        }
                        return orig.fill.apply(this, arguments);
                    };
                    sctx.stroke = function() {
                        var st = String(this.strokeStyle).toLowerCase().replace(/\\s+/g, "");
                        if (curArc) {
                            rings.push({ x: curArc.x, y: curArc.y, r: curArc.r, style: st, lw: this.lineWidth });
                        } else if (st === "#2dccd3" && curPath.length >= 2 && curPath[0][1] < plot.SH) {
                            if (Math.abs(curPath[0][0] - guestPk.x) < 10) guestStemDash = curDash.slice();
                        } else if (st.indexOf("226,27,121") >= 0 && curPath.length >= 2 && curPath[0][1] >= plot.SH) {
                            magentaWfOps.push("stroke");
                        }
                        return orig.stroke.apply(this, arguments);
                    };
                    sctx.fillRect = function(x, y, w, h) {
                        var fl = String(this.fillStyle).toLowerCase().replace(/\\s+/g, "");
                        if (fl === "#e21b79" && h === 28) magentaBoxes.push({ x: x, y: y, w: w, h: h });
                        if (fl.indexOf("226,27,121") >= 0 && y >= plot.SH) magentaWfOps.push("fillRect");
                        return orig.fillRect.apply(this, arguments);
                    };
                    sctx.strokeRect = function(x, y, w, h) {
                        var st = String(this.strokeStyle).toLowerCase();
                        if (st === "#2dccd3" && h === 34 && this.lineWidth === 2) {
                            darkFocusedCyanBorders.push({ x: x, y: y, w: w, h: h });
                        }
                        return orig.strokeRect.apply(this, arguments);
                    };
                    sctx.fillText = function(txt, x, y) {
                        texts.push({ text: String(txt), x: x, y: y });
                        return orig.fillText.apply(this, arguments);
                    };

                    try {
                        window.hudScopeLoop();
                    } finally {
                        for (var k in orig) sctx[k] = orig[k];
                    }

                    return {
                        hover: window.HUD_HOVER,
                        guestX: guestPk.x,
                        watchX: watchPk.x,
                        diamonds: diamonds,
                        rings: rings,
                        magentaBoxes: magentaBoxes,
                        darkFocusedCyanBorders: darkFocusedCyanBorders,
                        magentaWfOps: magentaWfOps,
                        guestStemDash: guestStemDash,
                        texts: texts
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected errors: {errors}")
            self.assertEqual(res["hover"], "w:aa:bb:cc:11:00:02")

            # Only the watched peak has a magenta diamond and magenta [LOCK] box
            self.assertEqual(len(res["diamonds"]), 1)
            self.assertAlmostEqual(res["diamonds"][0]["cx"], res["watchX"], delta=1.0)
            self.assertEqual(len(res["magentaBoxes"]), 1)

            # Hovered unwatched peak renders white (r=6) + cyan (r=9) rings, solid stem, cyan focus border, and zero magenta waterfall ops
            white_rings = [rg for rg in res["rings"] if rg["style"] == "#ffffff" and abs(rg["r"] - 6) < 0.1]
            cyan_rings = [rg for rg in res["rings"] if rg["style"] == "#2dccd3" and abs(rg["r"] - 9) < 0.1]
            self.assertEqual(len(white_rings), 1)
            self.assertEqual(len(cyan_rings), 1)
            self.assertAlmostEqual(cyan_rings[0]["x"], res["guestX"], delta=1.0)
            self.assertEqual(res["guestStemDash"], [])
            self.assertEqual(len(res["darkFocusedCyanBorders"]), 1)
            self.assertEqual(res["magentaWfOps"], [])

            all_texts = [t["text"] for t in res["texts"]]
            self.assertTrue(any("[LOCK] WATCH_AP" in t for t in all_texts))
            self.assertFalse(any("[LOCK] GUEST_5G" in t for t in all_texts))
            self.assertTrue(any("GUEST_5G (-54 dBm)" in t for t in all_texts), f"Expected snapped emitter in readout chip, got {all_texts}")
        finally:
            ctx.close()

    def test_touch_scrubbing_swipe_exclusion_tap_drawer_and_cancel(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1024, "height": 600})
        try:
            self._seed_scope_data(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var plot = window.HUD_SCOPE_PLOT;
                    var r = sc.getBoundingClientRect();
                    var toClientX = function(lx) { return r.left + lx * (r.width / plot.W); };
                    var toClientY = function(ly) { return r.top + ly * (r.height / plot.H); };

                    var guestPk = null;
                    for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                        if (window.HUD_PEAKS[i].c.skey === "w:aa:bb:cc:11:00:02") { guestPk = window.HUD_PEAKS[i]; break; }
                    }

                    var opened = [];
                    var origOpenDrawer = window.openDrawer;
                    window.openDrawer = function(skey) { opened.push(skey); };

                    function mkTouch(id, x, y) {
                        return new Touch({ identifier: id, target: sc, clientX: x, clientY: y });
                    }
                    function fireTouch(type, touches, changed) {
                        var ev = new TouchEvent(type, {
                            bubbles: true,
                            cancelable: true,
                            touches: touches,
                            targetTouches: touches,
                            changedTouches: changed
                        });
                        sc.dispatchEvent(ev);
                        return ev.defaultPrevented;
                    }

                    try {
                        // 1. Horizontal touch drag across #hudScopeC starting on guestPk and dragging 160px left
                        var startX = toClientX(guestPk.x);
                        var midY = toClientY(plot.baseNear - plot.peakH * 0.45);
                        var tStart = mkTouch(1, startX, midY);
                        fireTouch("touchstart", [tStart], [tStart]);
                        var duringStart = {
                            view: window.VIEW,
                            ptrActive: window.HUD_PTR.active,
                            ptrTouch: window.HUD_PTR.touch,
                            hover: window.HUD_HOVER
                        };

                        var dragEndX = startX - 160;
                        var tMove = mkTouch(1, dragEndX, midY);
                        var movePrevented = fireTouch("touchmove", [tMove], [tMove]);
                        window.hudScopeLoop();
                        var duringMove = {
                            view: window.VIEW,
                            ptrActive: window.HUD_PTR.active,
                            ptrTouch: window.HUD_PTR.touch,
                            ptrX: window.HUD_PTR.x,
                            movePrevented: movePrevented
                        };

                        var tEnd = mkTouch(1, dragEndX, midY);
                        fireTouch("touchend", [], [tEnd]);
                        var afterDrag = {
                            view: window.VIEW,
                            ptrActive: window.HUD_PTR.active,
                            ptrTouch: window.HUD_PTR.touch,
                            hover: window.HUD_HOVER,
                            opened: opened.slice()
                        };

                        // 2. Short tap within 24px of guestPk -> opens drawer
                        opened = [];
                        var tapX = toClientX(guestPk.x) + 4;
                        var tapStart = mkTouch(2, tapX, midY);
                        fireTouch("touchstart", [tapStart], [tapStart]);
                        var tapEnd = mkTouch(2, tapX + 2, midY + 1);
                        fireTouch("touchend", [], [tapEnd]);
                        var afterTap = {
                            view: window.VIEW,
                            ptrActive: window.HUD_PTR.active,
                            opened: opened.slice()
                        };

                        // 3. touchcancel mid-scrub clears pointer state and hover
                        var cStart = mkTouch(3, toClientX(guestPk.x), midY);
                        fireTouch("touchstart", [cStart], [cStart]);
                        var beforeCancel = { ptrActive: window.HUD_PTR.active, hover: window.HUD_HOVER };
                        fireTouch("touchcancel", [], [cStart]);
                        var afterCancel = { ptrActive: window.HUD_PTR.active, ptrTouch: window.HUD_PTR.touch, hover: window.HUD_HOVER };

                        return {
                            expectedKey: guestPk.c.skey,
                            excluded: window.isSwipeExcludedTarget(sc),
                            duringStart: duringStart,
                            duringMove: duringMove,
                            afterDrag: afterDrag,
                            afterTap: afterTap,
                            beforeCancel: beforeCancel,
                            afterCancel: afterCancel
                        };
                    } finally {
                        window.openDrawer = origOpenDrawer;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected errors: {errors}")
            self.assertTrue(res["excluded"])
            self.assertEqual(res["duringStart"]["view"], "hud")
            self.assertTrue(res["duringStart"]["ptrActive"])
            self.assertTrue(res["duringStart"]["ptrTouch"])
            self.assertEqual(res["duringStart"]["hover"], res["expectedKey"])

            self.assertEqual(res["duringMove"]["view"], "hud")
            self.assertTrue(res["duringMove"]["ptrActive"])
            self.assertTrue(res["duringMove"]["ptrTouch"])
            self.assertTrue(res["duringMove"]["movePrevented"])

            self.assertEqual(res["afterDrag"]["view"], "hud", "Horizontal drag on #hudScopeC must never switch tabs")
            self.assertFalse(res["afterDrag"]["ptrActive"])
            self.assertFalse(res["afterDrag"]["ptrTouch"])
            self.assertIsNone(res["afterDrag"]["hover"])
            self.assertEqual(res["afterDrag"]["opened"], [], "Dragging past tap threshold must not open contact drawer")

            self.assertEqual(res["afterTap"]["view"], "hud")
            self.assertFalse(res["afterTap"]["ptrActive"])
            self.assertEqual(res["afterTap"]["opened"], [res["expectedKey"]])

            self.assertTrue(res["beforeCancel"]["ptrActive"])
            self.assertEqual(res["beforeCancel"]["hover"], res["expectedKey"])
            self.assertFalse(res["afterCancel"]["ptrActive"])
            self.assertFalse(res["afterCancel"]["ptrTouch"])
            self.assertIsNone(res["afterCancel"]["hover"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
