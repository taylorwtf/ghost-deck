"""Regression tests for HUD scope two-row priority lanes, watch-first sorting, and distinct hover state."""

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


class TestScopePriorityLanesStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_helpers_and_scope_loop_strict_es5(self):
        for fn_sig in (
            "function hudSortPeaks(a,b)",
            "function hudLaneFits(boxes,boxL,boxR)",
            "function hudNudgeInLane(boxes,prefTx,tw,minTx,maxTx)",
            "function hudDrawLeader(x,co,strokeStyle,lineW,dash)",
            "function hudScopeLoop()",
        ):
            body = _extract_function_body(self.html, fn_sig)
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {fn_sig}")
            self.assertNotIn("=>", body, f"Arrow function in {fn_sig}")
            self.assertNotIn("`", body, f"Template literal in {fn_sig}")

    def test_watched_and_hovered_split_and_waterfall_guard(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        self.assertIn("watched:watched,hovered:hovered", hud_body)
        self.assertIn("peaks.sort(hudSortPeaks)", hud_body)
        self.assertIn("p3.watched?", hud_body)
        self.assertNotIn("p3.hot", hud_body)
        self.assertIn("HUD_LANE_Y=[30,62]", self.html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestScopePriorityLanesBrowser(unittest.TestCase):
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

    def _open_hud(self, viewport=None):
        vp = viewport or {"width": 1280, "height": 800}
        ctx = self.browser.new_context(viewport=vp)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.add_init_script(
            """
            (function() {
                window.__scopeCapture = { active: false, boxes: [], texts: [], strokes: [], diamonds: 0 };
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (window.__scopeCapture.active && this.canvas && this.canvas.id === 'hudScopeC') {
                        if (h === 28 && (w === 160 || w === 136)) {
                            window.__scopeCapture.boxes.push({
                                x: x, y: y, w: w, h: h, fill: String(this.fillStyle).toLowerCase()
                            });
                        }
                    }
                    return origFillRect.apply(this, arguments);
                };
                var origStrokeRect = CanvasRenderingContext2D.prototype.strokeRect;
                CanvasRenderingContext2D.prototype.strokeRect = function(x, y, w, h) {
                    if (window.__scopeCapture.active && this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__scopeCapture.strokes.push({
                            x: x, y: y, w: w, h: h, stroke: String(this.strokeStyle).toLowerCase()
                        });
                    }
                    return origStrokeRect.apply(this, arguments);
                };
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                    if (window.__scopeCapture.active && this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__scopeCapture.texts.push({
                            text: String(text), x: x, y: y, fill: String(this.fillStyle).toLowerCase()
                        });
                    }
                    return origFillText.apply(this, arguments);
                };
                var origFill = CanvasRenderingContext2D.prototype.fill;
                CanvasRenderingContext2D.prototype.fill = function() {
                    if (window.__scopeCapture.active && this.canvas && this.canvas.id === 'hudScopeC') {
                        if (String(this.fillStyle).toLowerCase() === '#e21b79') {
                            window.__scopeCapture.diamonds++;
                        }
                    }
                    return origFill.apply(this, arguments);
                };
            })();
            """
        )

        page.goto(self.base_url, wait_until="load")
        page.wait_for_timeout(300)
        page.locator("#enterB").click()
        page.wait_for_timeout(450)
        return ctx, page, errors

    def _capture_single_frame(self, page, emitters, watch_keys, hover_key=None):
        return page.evaluate(
            """({emitters, watchKeys, hoverKey}) => {
                window.HUD_CONS = emitters;
                window.WATCH = {};
                for (var i = 0; i < watchKeys.length; i++) {
                    window.WATCH[watchKeys[i]] = { note: "test" };
                }
                window.HUD_HOVER = hoverKey || null;
                window.__scopeCapture = { active: true, boxes: [], texts: [], strokes: [], diamonds: 0 };
                window.hudScopeLoop();
                window.__scopeCapture.active = false;
                var boxes = window.__scopeCapture.boxes;
                var maxOverlap = 0;
                var overlaps = [];
                for (var a = 0; a < boxes.length; a++) {
                    for (var b = a + 1; b < boxes.length; b++) {
                        var ox = Math.max(0, Math.min(boxes[a].x + boxes[a].w, boxes[b].x + boxes[b].w) - Math.max(boxes[a].x, boxes[b].x));
                        var oy = Math.max(0, Math.min(boxes[a].y + boxes[a].h, boxes[b].y + boxes[b].h) - Math.max(boxes[a].y, boxes[b].y));
                        var area = ox * oy;
                        if (area > 0) {
                            overlaps.push({ a: boxes[a], b: boxes[b], area: area });
                            if (area > maxOverlap) maxOverlap = area;
                        }
                    }
                }
                return {
                    boxes: boxes,
                    texts: window.__scopeCapture.texts,
                    strokes: window.__scopeCapture.strokes,
                    diamonds: window.__scopeCapture.diamonds,
                    maxOverlap: maxOverlap,
                    overlaps: overlaps,
                    callouts: window.HUD_CALLOUTS.map(function(c) {
                        return { skey: c.skey, tx: c.tx, ty: c.ty, tw: c.tw, th: c.th, tag: c.tag, watched: c.watched, hovered: c.hovered, sig: c.sig };
                    })
                };
            }""",
            {"emitters": emitters, "watchKeys": watch_keys, "hoverKey": hover_key},
        )

    def test_case_a_dense_adjacent_watched_zero_overlap(self):
        ctx, page, errors = self._open_hud()
        try:
            emitters = [
                {"skey": "lte:1", "id": "PCI-101", "mhz": 1950, "sig": -52},
                {"skey": "w:2g1", "id": "OFFICE-MAIN", "mhz": 2412, "sig": -38},
                {"skey": "w:2g2", "id": "WATCH-2G-A", "mhz": 2417, "sig": -44},
                {"skey": "w:2g3", "id": "WATCH-2G-B", "mhz": 2422, "sig": -49},
                {"skey": "w:2g4", "id": "GUEST-NET", "mhz": 2437, "sig": -55},
                {"skey": "w:2g5", "id": "IOT-MESH", "mhz": 2462, "sig": -61},
                {"skey": "w:5g1", "id": "WATCH-5G-36", "mhz": 5180, "sig": -42},
                {"skey": "w:5g2", "id": "WATCH-5G-40", "mhz": 5200, "sig": -46},
                {"skey": "w:5g3", "id": "CORP-5G-44", "mhz": 5220, "sig": -50},
                {"skey": "w:5g4", "id": "LAB-5G-149", "mhz": 5745, "sig": -58},
            ]
            watch_keys = ["w:2g2", "w:2g3", "w:5g1", "w:5g2"]
            res = self._capture_single_frame(page, emitters, watch_keys)

            self.assertEqual(errors, [])
            self.assertEqual(res["maxOverlap"], 0, f"Found overlapping callout boxes: {res['overlaps']}")
            self.assertEqual(res["overlaps"], [])

            watched_callouts = [c for c in res["callouts"] if c["watched"]]
            self.assertEqual(len(watched_callouts), 4, f"Expected all 4 watched emitters labeled, got {watched_callouts}")
            watched_keys_drawn = {c["skey"] for c in watched_callouts}
            self.assertEqual(watched_keys_drawn, set(watch_keys))
            self.assertEqual(res["diamonds"], 4)

            ys = {b["y"] for b in res["boxes"]}
            self.assertTrue(ys.issubset({30, 62}), f"Boxes must sit in lane 0 (30) or lane 1 (62), got {ys}")
            self.assertEqual(ys, {30, 62}, "Dense adjacent watched emitters should stagger across both lanes")
        finally:
            ctx.close()

    def test_case_b_eighth_ranked_weak_watched_emitter_gets_lock(self):
        ctx, page, errors = self._open_hud()
        try:
            emitters = [
                {"skey": "u:1", "id": "STRONG-01", "mhz": 900, "sig": -34},
                {"skey": "u:2", "id": "STRONG-02", "mhz": 1800, "sig": -38},
                {"skey": "u:3", "id": "STRONG-03", "mhz": 2412, "sig": -42},
                {"skey": "u:4", "id": "STRONG-04", "mhz": 2437, "sig": -46},
                {"skey": "u:5", "id": "STRONG-05", "mhz": 2462, "sig": -50},
                {"skey": "u:6", "id": "STRONG-06", "mhz": 5180, "sig": -54},
                {"skey": "u:7", "id": "STRONG-07", "mhz": 5500, "sig": -58},
                {"skey": "w:weak", "id": "WEAK-TARGET", "mhz": 5745, "sig": -72},
            ]
            res = self._capture_single_frame(page, emitters, ["w:weak"])

            self.assertEqual(errors, [])
            self.assertEqual(res["maxOverlap"], 0)
            weak_co = [c for c in res["callouts"] if c["skey"] == "w:weak"]
            self.assertEqual(len(weak_co), 1, "8th-ranked watched emitter must receive a callout")
            self.assertTrue(weak_co[0]["tag"].startswith("[LOCK] "))
            self.assertEqual(res["diamonds"], 1)

            magenta_boxes = [b for b in res["boxes"] if b["fill"] == "#e21b79"]
            self.assertEqual(len(magenta_boxes), 1)
            self.assertEqual(magenta_boxes[0]["w"], 160)
        finally:
            ctx.close()

    def test_case_c_hover_unwatched_distinct_cyan_style_and_no_waterfall_magenta(self):
        ctx, page, errors = self._open_hud()
        try:
            emitters = [
                {"skey": "u:hover", "id": "OFFICE-MAIN", "mhz": 2437, "sig": -42},
                {"skey": "w:watch", "id": "WATCH-5G", "mhz": 5200, "sig": -50},
                {"skey": "u:other", "id": "GUEST-NET", "mhz": 5745, "sig": -56},
            ]
            page.evaluate(
                """({emitters}) => {
                    window.HUD_CONS = emitters;
                    window.WATCH = { "w:watch": { note: "watched" } };
                    window.HUD_HOVER = null;
                    window.hudScopeLoop();
                }""",
                {"emitters": emitters},
            )

            # Locate the unwatched peak's canvas X and trigger a real mousemove over #hudScopeC
            target_client = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    var pk = window.HUD_PEAKS.find(function(p) { return p.c.skey === "u:hover"; });
                    return {
                        x: r.left + pk.x * (r.width / 1818),
                        y: r.top + r.height * 0.45
                    };
                }"""
            )
            page.mouse.move(target_client["x"], target_client["y"])
            page.wait_for_timeout(120)

            res = page.evaluate(
                """() => {
                    window.__scopeCapture = { active: true, boxes: [], texts: [], strokes: [], diamonds: 0 };
                    window.hudScopeLoop();
                    window.__scopeCapture.active = false;
                    return {
                        hoverKey: window.HUD_HOVER,
                        boxes: window.__scopeCapture.boxes,
                        texts: window.__scopeCapture.texts,
                        strokes: window.__scopeCapture.strokes,
                        diamonds: window.__scopeCapture.diamonds,
                        callouts: window.HUD_CALLOUTS.map(function(c) {
                            return { skey: c.skey, tag: c.tag, watched: c.watched, hovered: c.hovered, tx: c.tx, ty: c.ty, tw: c.tw };
                        })
                    };
                }"""
            )

            self.assertEqual(errors, [])
            self.assertEqual(res["hoverKey"], "u:hover")

            hover_co = [c for c in res["callouts"] if c["skey"] == "u:hover"][0]
            watch_co = [c for c in res["callouts"] if c["skey"] == "w:watch"][0]

            # Unwatched hover must NOT have [LOCK] prefix
            self.assertEqual(hover_co["tag"], "OFFICE-MAIN")
            self.assertFalse(hover_co["tag"].startswith("[LOCK]"))
            # Watched emitter retains [LOCK] prefix
            self.assertTrue(watch_co["tag"].startswith("[LOCK] "))

            # Exactly 1 magenta box and 1 diamond (for watched only)
            magenta_boxes = [b for b in res["boxes"] if b["fill"] == "#e21b79"]
            navy_hover_boxes = [b for b in res["boxes"] if b["fill"] == "#0b1628"]
            self.assertEqual(len(magenta_boxes), 1)
            self.assertEqual(len(navy_hover_boxes), 1)
            self.assertEqual(res["diamonds"], 1)

            # Cyan border (#2dccd3) and cyan 11x11 square focus ring drawn for hovered unwatched peak
            cyan_strokes = [s for s in res["strokes"] if s["stroke"] == "#2dccd3"]
            self.assertTrue(
                any(s["w"] == 11 and s["h"] == 11 for s in cyan_strokes),
                f"Expected 11x11 cyan square focus ring, got {cyan_strokes}",
            )
            self.assertTrue(
                any(s["w"] == 135 and s["h"] == 27 for s in cyan_strokes),
                f"Expected cyan border around hovered box, got {cyan_strokes}",
            )

            # Waterfall isolation: clear WATCH, reset HUD_WF to black, hover unwatched peak for 2s
            page.evaluate(
                """() => {
                    window.WATCH = {};
                    window.HUD_HOVER = "u:hover";
                    var wctx = window.HUD_WF.getContext("2d");
                    wctx.fillStyle = "#000000";
                    wctx.fillRect(0, 0, window.HUD_WF.width, window.HUD_WF.height);
                }"""
            )
            page.wait_for_timeout(2050)

            wf_stats = page.evaluate(
                """() => {
                    var wctx = window.HUD_WF.getContext("2d");
                    var img = wctx.getImageData(0, 0, window.HUD_WF.width, window.HUD_WF.height).data;
                    var magentaPx = 0, cyanPx = 0;
                    for (var i = 0; i < img.length; i += 4) {
                        var r = img[i], g = img[i + 1], b = img[i + 2];
                        if (r > 120 && r > g + 60 && b > 40) magentaPx++;
                        if (g > 80 && b > 80 && g > r + 40) cyanPx++;
                    }
                    return { magentaPx: magentaPx, cyanPx: cyanPx };
                }"""
            )
            self.assertEqual(
                wf_stats["magentaPx"],
                0,
                f"Hovering an unwatched peak must write 0 magenta pixels to HUD_WF, got {wf_stats}",
            )
            self.assertGreater(
                wf_stats["cyanPx"],
                0,
                "Expected active cyan waterfall pixels while hovering unwatched peak",
            )
        finally:
            ctx.close()

    def test_scope_head_single_row_at_1280x800(self):
        ctx, page, errors = self._open_hud(viewport={"width": 1280, "height": 800})
        try:
            head_metrics = page.evaluate(
                """() => {
                    var h = document.getElementById("scopeHead");
                    var r = h.getBoundingClientRect();
                    return {
                        height: r.height,
                        scrollWidth: h.scrollWidth,
                        clientWidth: h.clientWidth
                    };
                }"""
            )
            self.assertEqual(errors, [])
            self.assertLessEqual(head_metrics["height"], 36)
            self.assertLessEqual(head_metrics["scrollWidth"], head_metrics["clientWidth"] + 1)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
