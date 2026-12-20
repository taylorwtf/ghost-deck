"""Regression tests for #hudScopeC crosshair reticle, live readout, touch inspection, and hover/WATCH decoupling."""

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


class TestHudScopeReticleStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_hud_scope_loop_and_helpers_are_strict_es5_without_layout_reads(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        freq_body = _extract_function_body(self.html, "function hudScopeFreqMhz(")
        fmt_body = _extract_function_body(self.html, "function hudFormatFreq(")

        for name, body in (
            ("hudScopeLoop", hud_body),
            ("hudScopeFreqMhz", freq_body),
            ("hudFormatFreq", fmt_body),
        ):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")
            self.assertNotIn("?.", body, f"Optional chaining in {name}")
            self.assertNotIn("??", body, f"Nullish coalescing in {name}")

        for forbidden in (
            "clientWidth",
            "clientHeight",
            "getBoundingClientRect",
            "offsetTop",
            "offsetHeight",
        ):
            self.assertNotIn(
                forbidden,
                hud_body,
                f"hudScopeLoop() must not perform per-frame layout reads: {forbidden}",
            )

    def test_swipe_exclusion_and_touch_handlers_present(self):
        excl_body = _extract_function_body(self.html, "function isSwipeExcludedTarget(")
        self.assertIn('cur.id==="hudScopeC"', excl_body)

        start = self.html.index('(function(){var sc=$("hudScopeC");if(!sc)return;')
        end = self.html.index("function chirp(", start)
        handler_snippet = self.html[start:end]

        for event_name in ("touchstart", "touchmove", "touchend", "touchcancel"):
            self.assertIn(f'"{event_name}"', handler_snippet)
        self.assertNotRegex(handler_snippet, r"\b(?:let|const)\s+")
        self.assertNotIn("=>", handler_snippet)
        self.assertNotIn("`", handler_snippet)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeReticleBrowser(unittest.TestCase):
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

    def _open_hud_with_emitters(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.add_init_script(
            """
            (function() {
                window.__scopeLog = {
                    recording: false,
                    fillTexts: [],
                    strokes: [],
                    fillRects: [],
                    arcs: []
                };
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                    if (window.__scopeLog.recording && this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__scopeLog.fillTexts.push({
                            txt: String(txt), x: x, y: y, fillStyle: this.fillStyle
                        });
                    }
                    return origFillText.apply(this, arguments);
                };
                var origMoveTo = CanvasRenderingContext2D.prototype.moveTo;
                var origLineTo = CanvasRenderingContext2D.prototype.lineTo;
                var origBeginPath = CanvasRenderingContext2D.prototype.beginPath;
                var origStroke = CanvasRenderingContext2D.prototype.stroke;
                var origArc = CanvasRenderingContext2D.prototype.arc;
                var curSegs = [];
                var lastPt = null;
                CanvasRenderingContext2D.prototype.beginPath = function() {
                    if (this.canvas && this.canvas.id === 'hudScopeC') {
                        curSegs = [];
                        lastPt = null;
                    }
                    return origBeginPath.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.moveTo = function(x, y) {
                    if (this.canvas && this.canvas.id === 'hudScopeC') {
                        lastPt = [x, y];
                    }
                    return origMoveTo.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.lineTo = function(x, y) {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && lastPt) {
                        curSegs.push([lastPt[0], lastPt[1], x, y]);
                        lastPt = [x, y];
                    }
                    return origLineTo.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.arc = function(x, y, r) {
                    if (window.__scopeLog.recording && this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__scopeLog.arcs.push({ x: x, y: y, r: r, strokeStyle: this.strokeStyle });
                    }
                    return origArc.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.stroke = function() {
                    if (window.__scopeLog.recording && this.canvas && this.canvas.id === 'hudScopeC' && curSegs.length) {
                        window.__scopeLog.strokes.push({
                            strokeStyle: this.strokeStyle,
                            segs: curSegs.slice(0)
                        });
                    }
                    return origStroke.apply(this, arguments);
                };
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (window.__scopeLog.recording && this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__scopeLog.fillRects.push({
                            x: x, y: y, w: w, h: h, fillStyle: this.fillStyle
                        });
                    }
                    return origFillRect.apply(this, arguments);
                };
            })();
            """
        )

        page.goto(self.base_url, wait_until="load")
        page.wait_for_timeout(200)
        page.locator("#enterB").click()
        page.wait_for_timeout(300)

        # Seed deterministic emitters: one watched target and two unwatched emitters
        page.evaluate(
            """() => {
                WATCH = { 'wifi:aa:bb:cc:dd:ee:02': true };
                updateHudScope([
                    { skey: 'wifi:aa:bb:cc:dd:ee:01', id: 'OFFICE-MAIN', mhz: 2437, sig: -39, type: 'WIFI' },
                    { skey: 'wifi:aa:bb:cc:dd:ee:02', id: 'CORP-CORE-5', mhz: 5180, sig: -46, type: 'WIFI' },
                    { skey: 'lte:pci:101', id: 'LTE-B12-101', mhz: 734, sig: -72, type: 'LTE' }
                ]);
                hudScopeLoop();
            }"""
        )
        return ctx, page, errors

    def _capture_single_frame(self, page):
        return page.evaluate(
            """() => {
                window.__scopeLog.fillTexts = [];
                window.__scopeLog.strokes = [];
                window.__scopeLog.fillRects = [];
                window.__scopeLog.arcs = [];
                window.__scopeLog.recording = true;
                hudScopeLoop();
                window.__scopeLog.recording = false;
                return {
                    fillTexts: window.__scopeLog.fillTexts,
                    strokes: window.__scopeLog.strokes,
                    fillRects: window.__scopeLog.fillRects,
                    arcs: window.__scopeLog.arcs,
                    ptr: { active: HUD_PTR.active, x: HUD_PTR.x, y: HUD_PTR.y, touch: HUD_PTR.touch },
                    hover: HUD_HOVER,
                    sweepU: HUD_SWEEP_U
                };
            }"""
        )

    def test_idle_sweep_clipped_below_callouts(self):
        ctx, page, errors = self._open_hud_with_emitters()
        try:
            frame = self._capture_single_frame(page)
            self.assertEqual(errors, [])
            self.assertFalse(frame["ptr"]["active"])

            # Find idle vertical sweep line (rgba(45, 204, 211, 0.34), single vertical segment)
            sweep_strokes = [
                s for s in frame["strokes"]
                if ("45, 204, 211, 0.34" in s["strokeStyle"] or "45,204,211,0.34" in s["strokeStyle"])
                and len(s["segs"]) == 1
                and abs(s["segs"][0][0] - s["segs"][0][2]) < 0.01
            ]
            self.assertEqual(len(sweep_strokes), 1, f"Expected 1 idle sweep stroke, got {sweep_strokes}")
            seg = sweep_strokes[0]["segs"][0]
            self.assertGreaterEqual(seg[1], 62, f"Idle sweep line must start at y >= 62, got {seg}")
            self.assertLessEqual(seg[3], 312, f"Idle sweep line must end at y <= SH-20 (312), got {seg}")
        finally:
            ctx.close()

    def test_reticle_over_empty_space_and_waterfall_clear(self):
        ctx, page, errors = self._open_hud_with_emitters()
        try:
            box = page.locator("#hudScopeC").bounding_box()
            # Move to empty spectrum space (x ~ 600 internal px, y ~ 186 internal px => ~-60 dBm)
            empty_x = box["x"] + box["width"] * (600.0 / 1818.0)
            empty_y = box["y"] + box["height"] * (186.0 / 404.0)
            page.mouse.move(empty_x, empty_y)

            f1 = self._capture_single_frame(page)
            self.assertEqual(errors, [])
            self.assertTrue(f1["ptr"]["active"])
            self.assertIsNone(f1["hover"])

            # Verify live readout chip contains frequency + calibrated dBm (~-60 dBm +/- 1 dBm CSS rounding)
            readout_texts = [t["txt"] for t in f1["fillTexts"] if "dBm" in t["txt"] and "\u00b7" in t["txt"]]
            self.assertEqual(len(readout_texts), 1, f"Expected 1 live readout chip, got {f1['fillTexts']}")
            m = re.search(r"(-?\d+)\s*dBm", readout_texts[0])
            self.assertIsNotNone(m, readout_texts[0])
            self.assertLessEqual(abs(int(m.group(1)) - (-60)), 1, readout_texts[0])

            # Verify idle sweep line is hidden while inspecting
            sweep_strokes = [
                s for s in f1["strokes"]
                if ("45, 204, 211, 0.34" in s["strokeStyle"] or "45,204,211,0.34" in s["strokeStyle"])
                and len(s["segs"]) == 1
                and abs(s["segs"][0][0] - s["segs"][0][2]) < 0.01
            ]
            self.assertEqual(len(sweep_strokes), 0, "Idle sweep line must be hidden while reticle is active")

            # Verify sweep phase stays paused across frames while inspecting
            page.wait_for_timeout(120)
            f2 = self._capture_single_frame(page)
            self.assertAlmostEqual(f1["sweepU"], f2["sweepU"], places=6)

            # Move into waterfall ribbon (y = 360 >= SH 332) -> must clear reticle and HUD_HOVER
            wf_y = box["y"] + box["height"] * (360.0 / 404.0)
            page.mouse.move(empty_x, wf_y)
            f3 = self._capture_single_frame(page)
            self.assertFalse(f3["ptr"]["active"])
            self.assertIsNone(f3["hover"])
        finally:
            ctx.close()

    def test_unwatched_hover_decoupled_from_watch_lock_style(self):
        ctx, page, errors = self._open_hud_with_emitters()
        try:
            # Find internal coordinates of unwatched peak OFFICE-MAIN
            peak_pos = page.evaluate(
                """() => {
                    for (var i = 0; i < HUD_PEAKS.length; i++) {
                        if (HUD_PEAKS[i].c.id === 'OFFICE-MAIN') {
                            return { x: HUD_PEAKS[i].x, y: HUD_PEAKS[i].y, skey: HUD_PEAKS[i].c.skey };
                        }
                    }
                    return null;
                }"""
            )
            self.assertIsNotNone(peak_pos)
            box = page.locator("#hudScopeC").bounding_box()
            client_x = box["x"] + box["width"] * (peak_pos["x"] / 1818.0)
            client_y = box["y"] + box["height"] * (peak_pos["y"] / 404.0)
            page.mouse.move(client_x, client_y)

            frame = self._capture_single_frame(page)
            self.assertEqual(errors, [])
            self.assertTrue(frame["ptr"]["active"])
            self.assertEqual(frame["hover"], peak_pos["skey"])

            texts = [t["txt"] for t in frame["fillTexts"]]
            # Watched peak keeps [LOCK], unwatched hovered peak must NOT have [LOCK]
            self.assertTrue(any("[LOCK] CORP-CORE-5" in t for t in texts), texts)
            self.assertFalse(any("[LOCK]" in t and "OFFICE-MAIN" in t for t in texts), texts)
            self.assertTrue(any(t == "OFFICE-MAIN" for t in texts), texts)

            # Exactly one magenta callout box (for CORP-CORE-5 only, not OFFICE-MAIN)
            magenta_boxes = [
                r for r in frame["fillRects"]
                if r["fillStyle"].lower() == "#e21b79" and r["h"] == 28
            ]
            self.assertEqual(len(magenta_boxes), 1, f"Expected 1 magenta [LOCK] box, got {magenta_boxes}")

            # Unwatched hovered peak renders a white outline ring (radius 6)
            self.assertTrue(
                any(a["r"] == 6 and abs(a["x"] - peak_pos["x"]) < 2 for a in frame["arcs"]),
                f"Expected white outline ring on hovered peak, got {frame['arcs']}",
            )

            # Move into waterfall directly below OFFICE-MAIN -> must clear hover
            wf_y = box["y"] + box["height"] * (365.0 / 404.0)
            page.mouse.move(client_x, wf_y)
            f_wf = self._capture_single_frame(page)
            self.assertFalse(f_wf["ptr"]["active"])
            self.assertIsNone(f_wf["hover"])
        finally:
            ctx.close()

    def test_touch_scrub_swipe_exclusion_and_tap_to_open_drawer(self):
        ctx, page, errors = self._open_hud_with_emitters()
        try:
            # Verify isSwipeExcludedTarget returns true for #hudScopeC
            excluded = page.evaluate("() => isSwipeExcludedTarget(document.getElementById('hudScopeC'))")
            self.assertTrue(excluded)

            # Horizontal touch drag across #hudScopeC must scrub reticle and NOT switch VIEW
            drag_res = page.evaluate(
                """() => {
                    var sc = document.getElementById('hudScopeC');
                    var r = sc.getBoundingClientRect();
                    var sx = r.left + r.width * 0.35;
                    var ex = r.left + r.width * 0.65;
                    var cy = r.top + r.height * 0.45;
                    var t1 = new Touch({ identifier: 1, target: sc, clientX: sx, clientY: cy });
                    var t2 = new Touch({ identifier: 1, target: sc, clientX: ex, clientY: cy });
                    sc.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t1], targetTouches: [t1], changedTouches: [t1] }));
                    var activeStart = HUD_PTR.active;
                    var xStart = HUD_PTR.x;
                    sc.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [t2], targetTouches: [t2], changedTouches: [t2] }));
                    var activeMove = HUD_PTR.active;
                    var xMove = HUD_PTR.x;
                    sc.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t2] }));
                    var activeEnd = HUD_PTR.active;
                    return {
                        view: VIEW,
                        activeStart: activeStart,
                        activeMove: activeMove,
                        activeEnd: activeEnd,
                        xStart: xStart,
                        xMove: xMove
                    };
                }"""
            )
            self.assertEqual(errors, [])
            self.assertEqual(drag_res["view"], "hud")
            self.assertTrue(drag_res["activeStart"])
            self.assertTrue(drag_res["activeMove"])
            self.assertFalse(drag_res["activeEnd"])
            self.assertGreater(drag_res["xMove"], drag_res["xStart"] + 100)

            # Tap on OFFICE-MAIN peak must open its detail drawer without switching views
            tap_res = page.evaluate(
                """() => {
                    var opened = null;
                    var origOpen = window.openDrawer;
                    window.openDrawer = function(k) { opened = k; };
                    var pk = null;
                    for (var i = 0; i < HUD_PEAKS.length; i++) {
                        if (HUD_PEAKS[i].c.id === 'OFFICE-MAIN') { pk = HUD_PEAKS[i]; break; }
                    }
                    var sc = document.getElementById('hudScopeC');
                    var r = sc.getBoundingClientRect();
                    var tx = r.left + r.width * (pk.x / 1818);
                    var ty = r.top + r.height * (pk.y / 404);
                    var t1 = new Touch({ identifier: 2, target: sc, clientX: tx, clientY: ty });
                    sc.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t1], targetTouches: [t1], changedTouches: [t1] }));
                    sc.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t1] }));
                    window.openDrawer = origOpen;
                    return { opened: opened, expected: pk.c.skey, view: VIEW, ptrActive: HUD_PTR.active };
                }"""
            )
            self.assertEqual(tap_res["opened"], tap_res["expected"])
            self.assertEqual(tap_res["view"], "hud")
            self.assertFalse(tap_res["ptrActive"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
