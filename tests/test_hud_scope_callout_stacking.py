"""Regression tests for HUD scope callout layering, marker avoidance, and adaptive stem anchors."""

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


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_function_body(src, func_sig):
    start = src.index(func_sig)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node],
        input=script_body,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


def _segment_pierces_diamond(x1, y1, x2, y2, cx, cy, radius=5.0):
    """Return True if any interior point of segment (x1,y1)->(x2,y2) lies strictly inside the L1 diamond."""
    steps = 40
    for k in range(1, steps):
        t = k / float(steps)
        px = x1 + (x2 - x1) * t
        py = y1 + (y2 - y1) * t
        if abs(px - cx) + abs(py - cy) < radius - 0.15:
            return True
    return False


def _rects_overlap(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _segment_intersects_rect(x1, y1, x2, y2, rect):
    """Return True if segment (x1,y1)->(x2,y2) intersects axis-aligned rect (l, t, r, b)."""
    l, t, r, b = rect
    if max(x1, x2) <= l or min(x1, x2) >= r or max(y1, y2) <= t or min(y1, y2) >= b:
        return False
    steps = 40
    for k in range(steps + 1):
        u = k / float(steps)
        px = x1 + (x2 - x1) * u
        py = y1 + (y2 - y1) * u
        if l < px < r and t < py < b:
            return True
    return False


def _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy, eps=1e-6):
    """Return True if closed segments (a->b) and (c->d) intersect or overlap."""
    if (
        max(ax, bx) < min(cx, dx) - eps
        or max(cx, dx) < min(ax, bx) - eps
        or max(ay, by) < min(cy, dy) - eps
        or max(cy, dy) < min(ay, by) - eps
    ):
        return False
    d1 = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    d2 = (bx - ax) * (dy - ay) - (by - ay) * (dx - ax)
    d3 = (dx - cx) * (ay - cy) - (dy - cy) * (ax - cx)
    d4 = (dx - cx) * (by - cy) - (dy - cy) * (bx - cx)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and (
        (d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)
    ):
        return True
    if abs(d1) <= eps and min(ax, bx) - eps <= cx <= max(ax, bx) + eps and min(ay, by) - eps <= cy <= max(ay, by) + eps:
        return True
    if abs(d2) <= eps and min(ax, bx) - eps <= dx <= max(ax, bx) + eps and min(ay, by) - eps <= dy <= max(ay, by) + eps:
        return True
    if abs(d3) <= eps and min(cx, dx) - eps <= ax <= max(cx, dx) + eps and min(cy, dy) - eps <= ay <= max(cy, dy) + eps:
        return True
    if abs(d4) <= eps and min(cx, dx) - eps <= bx <= max(cx, dx) + eps and min(cy, dy) - eps <= by <= max(cy, dy) + eps:
        return True
    return False


def _band_bounds_for_x(px, plot, hud_bins=120):
    """Return (band_id, band_left, band_right) for a peak x coordinate."""
    p_l = float(plot["pL"])
    p_r = float(plot["pR"])
    p_w = p_r - p_l
    bd1 = p_l + (30.0 / (hud_bins - 1)) * p_w
    bd2 = p_l + (70.0 / (hud_bins - 1)) * p_w
    if px < bd1:
        return ("A", p_l, bd1)
    if px < bd2:
        return ("B", bd1, bd2)
    return ("C", bd2, p_r)


class TestHudScopeCalloutStackingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.plot_body = _extract_function_body(cls.html, "function updateHudScopePlot(W,H)")

    def test_hud_scope_loop_is_strict_es5(self):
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
        for pat, desc in forbidden:
            self.assertIsNone(
                re.search(pat, self.hud_body),
                f"Found non-ES5 syntax ({desc}) in hudScopeLoop",
            )

        res = _run_node(
            "new Function("
            + json.dumps("function hudScopeLoop()" + self.hud_body)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

    def test_callout_placement_and_three_pass_structure(self):
        self.assertIn("placedCallouts=[]", self.hud_body)
        self.assertIn("function markerHits(", self.hud_body)
        self.assertIn("function slotHits(", self.hud_body)
        self.assertIn("Pass 1: leader stems", self.hud_body)
        self.assertIn("Pass 2: peak markers", self.hud_body)
        self.assertIn("Pass 3: callout boxes", self.hud_body)
        p1 = self.hud_body.index("Pass 1: leader stems")
        p2 = self.hud_body.index("Pass 2: peak markers")
        p3 = self.hud_body.index("Pass 3: callout boxes")
        self.assertLess(p1, p2)
        self.assertLess(p2, p3)
        # Ensure setLineDash is restored to DASH_SOLID between Pass 1 and Pass 2
        between_p1_p2 = self.hud_body[p1:p2]
        self.assertIn("setLineDash(A11Y.DASH_SOLID)", between_p1_p2)

    def test_update_hud_scope_plot_and_derived_geometry_are_strict_es5(self):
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
        for pat, desc in forbidden:
            self.assertIsNone(
                re.search(pat, self.plot_body),
                f"Found non-ES5 syntax ({desc}) in updateHudScopePlot",
            )

        res = _run_node(
            "new Function("
            + json.dumps("function updateHudScopePlot(W,H)" + self.plot_body)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])
        self.assertIn("minTopY=66", self.plot_body)
        self.assertNotIn("Math.max(58,", self.hud_body)
        self.assertIn("minMarkerY=Math.max(12,topY)", self.hud_body)
        self.assertIn("topLaneY=Math.max(30,Math.min(34,topY-34))", self.hud_body)

    def test_collision_free_lane_allocator_overflow_pill_and_maxwidth_clamping(self):
        # Marker-unaware fallback loop and forced lane-2 fallback must be removed
        self.assertNotIn("laneTy2", self.hud_body)
        self.assertNotIn("ty=Math.min(maxTy,ty+32)", self.hud_body)
        self.assertNotIn("markerBoxes.length<maxLbl", self.hud_body)
        # Bounded horizontal dodge, overflow count/pill, and maxWidth clamping must be present
        self.assertIn("dodgeStep", self.hud_body)
        self.assertIn("overflowWatchedCount", self.hud_body)
        self.assertIn('" LOCK"', self.hud_body)
        self.assertIn("Math.max(1,btw-14)", self.hud_body)

    def test_adaptive_width_stem_corridors_and_unthrottled_markers(self):
        self.assertIn("function calloutStemPts(", self.hud_body)
        self.assertIn("placedStems=[]", self.hud_body)
        self.assertIn("function stemCorridorHits(", self.hud_body)
        self.assertIn("function stemHitsBoxes(", self.hud_body)
        self.assertIn("function stemHitsMarkers(", self.hud_body)
        self.assertIn("function stemHitsStems(", self.hud_body)
        self.assertIn("function segHitsRect(", self.hud_body)
        self.assertIn("function segsIntersect(", self.hud_body)
        self.assertIn("measureCalloutTextW(", self.hud_body)
        self.assertNotIn("if(overlap&&p2.hot)", self.hud_body)
        self.assertNotIn("markerBoxes.length>=maxLbl", self.hud_body)

    def test_stem_collision_helpers_and_band_clamp_in_node_es5(self):
        seg_rect_fn = "function segHitsRect(x1,y1,x2,y2,l,r,t,b)" + _extract_function_body(
            self.hud_body, "function segHitsRect(x1,y1,x2,y2,l,r,t,b)"
        )
        segs_int_fn = "function segsIntersect(ax,ay,bx,by,cx,cy,dx,dy)" + _extract_function_body(
            self.hud_body, "function segsIntersect(ax,ay,bx,by,cx,cy,dx,dy)"
        )
        stem_mk_fn = "function stemHitsMarkers(pts,skipIdx)" + _extract_function_body(
            self.hud_body, "function stemHitsMarkers(pts,skipIdx)"
        )
        stem_st_fn = "function stemHitsStems(pts)" + _extract_function_body(
            self.hud_body, "function stemHitsStems(pts)"
        )
        push_st_fn = "function pushStemCorridors(pts)" + _extract_function_body(
            self.hud_body, "function pushStemCorridors(pts)"
        )
        script = "\n".join([
            "var markerBoxes = [[94, 106, 94, 106], [194, 206, 94, 106]];",
            "var placedStems = [];",
            seg_rect_fn,
            segs_int_fn,
            push_st_fn,
            stem_mk_fn,
            stem_st_fn,
            "pushStemCorridors([[100, 95], [100, 46], [180, 46]]);",
            "var res = {",
            "  rectDiagHit: segHitsRect(90, 90, 110, 110, 94, 106, 94, 106),",
            "  rectDiagMiss: segHitsRect(90, 80, 110, 80, 94, 106, 94, 106),",
            "  segCross: segsIntersect(0, 0, 10, 10, 0, 10, 10, 0),",
            "  segParallel: segsIntersect(0, 0, 10, 0, 0, 5, 10, 5),",
            "  segCollinearOverlap: segsIntersect(0, 0, 10, 0, 5, 0, 15, 0),",
            "  skipOwnMarker: stemHitsMarkers([[100, 95], [100, 46]], 0),",
            "  hitSiblingMarker: stemHitsMarkers([[100, 95], [200, 95]], 0),",
            "  stemCrossExisting: stemHitsStems([[140, 80], [140, 20]]),",
            "  stemCorridorHit: stemHitsStems([[102, 95], [102, 46]]),",
            "  stemClear: stemHitsStems([[250, 120], [250, 80], [300, 80]])",
            "};",
            "console.log(JSON.stringify(res));",
        ])
        res = _run_node(script)
        self.assertTrue(res["rectDiagHit"])
        self.assertFalse(res["rectDiagMiss"])
        self.assertTrue(res["segCross"])
        self.assertFalse(res["segParallel"])
        self.assertTrue(res["segCollinearOverlap"])
        self.assertFalse(res["skipOwnMarker"])
        self.assertTrue(res["hitSiblingMarker"])
        self.assertTrue(res["stemCrossExisting"])
        self.assertTrue(res["stemCorridorHit"])
        self.assertFalse(res["stemClear"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeCalloutStackingBrowser(unittest.TestCase):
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

    def _open_hud_page(self, viewport=None, device_scale_factor=1):
        vp = viewport or {"width": 1280, "height": 800}
        ctx = self.browser.new_context(viewport=vp, device_scale_factor=device_scale_factor)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(250)
        page.locator("#enterB").click()
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _trace_frame(
        self,
        page,
        wifi_list,
        lte_list,
        watch_keys,
        sim_now=1766000000000,
        hover_key=None,
        pinned_key=None,
    ):
        """Render one hudScopeLoop frame while recording stems, diamonds, squares, focus rings, boxes, pills, and text."""
        return page.evaluate(
            """(cfg) => {
                var origDateNow = Date.now;
                var simNow = cfg.simNow || 1766000000000;
                Date.now = function() { return simNow; };
                var canvas = document.getElementById("hudScopeC");
                var ctx = canvas.getContext("2d");
                var orig = {
                    beginPath: ctx.beginPath,
                    moveTo: ctx.moveTo,
                    lineTo: ctx.lineTo,
                    arc: ctx.arc,
                    closePath: ctx.closePath,
                    stroke: ctx.stroke,
                    fill: ctx.fill,
                    fillRect: ctx.fillRect,
                    fillText: ctx.fillText,
                    setLineDash: ctx.setLineDash
                };
                var seq = 0;
                var curPath = [];
                var curArc = null;
                var curClosed = false;
                var curDash = [];
                var stems = [];
                var diamonds = [];
                var squares = [];
                var focusRings = [];
                var boxes = [];
                var pills = [];
                var freqChips = [];
                var texts = [];
                var dashAfterLastStem = null;

                try {
                    var tSec = simNow / 1000;
                    window.WATCH = {};
                    for (var wi = 0; wi < cfg.watchKeys.length; wi++) {
                        window.WATCH[cfg.watchKeys[wi]] = 1;
                    }
                    window.HUD_HOVER = cfg.hoverKey || null;
                    window.HUD_PINNED_LOCK = cfg.pinnedKey || null;
                    window.HISTS = {};
                    var wifi = cfg.wifi.map(function(w) {
                        return {
                            bssid: w.bssid,
                            ssid: w.ssid,
                            mhz: w.mhz,
                            chan: w.chan || 6,
                            rssi: w.rssi,
                            first: tSec - 60,
                            last: tSec
                        };
                    });
                    var lte = cfg.lte.map(function(c) {
                        return {
                            pci: c.pci,
                            earfcn: c.earfcn,
                            rsrp: c.rsrp,
                            t: tSec
                        };
                    });
                    window.M = {
                        state: { lte_cells: lte },
                        watchdog: { alerts: [] },
                        wifi: wifi
                    };
                    window.render();

                    ctx.beginPath = function() {
                        curPath = [];
                        curArc = null;
                        curClosed = false;
                        return orig.beginPath.apply(this, arguments);
                    };
                    ctx.moveTo = function(x, y) {
                        curPath.push([x, y]);
                        return orig.moveTo.apply(this, arguments);
                    };
                    ctx.lineTo = function(x, y) {
                        curPath.push([x, y]);
                        return orig.lineTo.apply(this, arguments);
                    };
                    ctx.arc = function(x, y, r) {
                        curArc = { x: x, y: y, r: r };
                        return orig.arc.apply(this, arguments);
                    };
                    ctx.closePath = function() {
                        curClosed = true;
                        return orig.closePath.apply(this, arguments);
                    };
                    ctx.setLineDash = function(d) {
                        curDash = Array.prototype.slice.call(d || []);
                        if (stems.length > 0 && diamonds.length === 0) {
                            dashAfterLastStem = curDash.slice();
                        }
                        return orig.setLineDash.apply(this, arguments);
                    };
                    ctx.stroke = function() {
                        seq++;
                        var st = String(this.strokeStyle).toLowerCase();
                        if ((st === "#e21b79" || st === "#2dccd3" || st === "rgba(45, 204, 211, 0.82)") && !curClosed && !curArc && curPath.length >= 2 && curPath.length <= 3) {
                            stems.push({
                                seq: seq,
                                style: st,
                                dash: curDash.slice(),
                                pts: curPath.map(function(p) { return [p[0], p[1]]; })
                            });
                        } else if (st === "#2dccd3" && curArc && Math.abs(curArc.r - 9) < 0.01) {
                            focusRings.push({
                                seq: seq,
                                cx: curArc.x,
                                cy: curArc.y,
                                r: curArc.r,
                                lineWidth: this.lineWidth
                            });
                        }
                        return orig.stroke.apply(this, arguments);
                    };
                    ctx.fill = function() {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if (fl === "#e21b79" && curClosed && curPath.length === 4) {
                            var cx = (curPath[1][0] + curPath[3][0]) / 2;
                            var cy = (curPath[0][1] + curPath[2][1]) / 2;
                            diamonds.push({
                                seq: seq,
                                cx: cx,
                                cy: cy,
                                pts: curPath.map(function(p) { return [p[0], p[1]]; })
                            });
                        }
                        return orig.fill.apply(this, arguments);
                    };
                    ctx.fillRect = function(x, y, w, h) {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if ((fl === "#e21b79" || fl === "#0a101d") && w >= 48 && w <= 160 && h === 28) {
                            boxes.push({
                                seq: seq,
                                hot: fl === "#e21b79",
                                x: x,
                                y: y,
                                w: w,
                                h: h
                            });
                        } else if (fl === "#e21b79" && h === 24) {
                            pills.push({
                                seq: seq,
                                x: x,
                                y: y,
                                w: w,
                                h: h
                            });
                        } else if (fl === "#0b1120" && w === 84 && h === 15) {
                            freqChips.push({
                                seq: seq,
                                x: x,
                                y: y,
                                w: w,
                                h: h
                            });
                        } else if (fl === "#ffffff" && w === 4 && h === 4) {
                            squares.push({
                                seq: seq,
                                cx: x + 2,
                                cy: y + 2
                            });
                        }
                        return orig.fillRect.apply(this, arguments);
                    };
                    ctx.fillText = function(text, x, y, maxWidth) {
                        seq++;
                        var mw = (typeof this.measureText === "function") ? this.measureText(String(text)).width : null;
                        texts.push({
                            seq: seq,
                            text: String(text),
                            x: x,
                            y: y,
                            maxWidth: (typeof maxWidth === "number") ? maxWidth : null,
                            measuredWidth: mw,
                            font: this.font
                        });
                        return orig.fillText.apply(this, arguments);
                    };

                    window.hudScopeLoop();

                    var hp = window.HUD_SCOPE_PLOT;
                    return {
                        stems: stems,
                        diamonds: diamonds,
                        squares: squares,
                        focusRings: focusRings,
                        boxes: boxes,
                        pills: pills,
                        freqChips: freqChips,
                        texts: texts,
                        dashAfterLastStem: dashAfterLastStem,
                        overflowPill: window.HUD_OVERFLOW_PILL ? {
                            label: window.HUD_OVERFLOW_PILL.label,
                            keys: window.HUD_OVERFLOW_PILL.keys.slice()
                        } : null,
                        plot: {
                            W: hp.W,
                            H: hp.H,
                            SH: hp.SH,
                            pL: hp.pL,
                            pR: hp.pR,
                            baseNear: hp.baseNear,
                            baseFar: hp.baseFar,
                            peakH: hp.peakH,
                            topY: hp.baseNear - hp.peakH
                        },
                        peaks: window.HUD_PEAKS.map(function(p) {
                            return {
                                x: p.x,
                                y: p.y,
                                ey: Math.max(Math.max(12, hp.baseNear - hp.peakH), p.y),
                                hot: p.hot,
                                watched: p.watched,
                                hovered: p.hovered,
                                pinned: p.pinned,
                                focused: p.focused,
                                sig: p.sig,
                                id: p.c.id,
                                skey: p.c.skey
                            };
                        })
                    };
                } finally {
                    ctx.beginPath = orig.beginPath;
                    ctx.moveTo = orig.moveTo;
                    ctx.lineTo = orig.lineTo;
                    ctx.arc = orig.arc;
                    ctx.closePath = orig.closePath;
                    ctx.stroke = orig.stroke;
                    ctx.fill = orig.fill;
                    ctx.fillRect = orig.fillRect;
                    ctx.fillText = orig.fillText;
                    ctx.setLineDash = orig.setLineDash;
                    Date.now = origDateNow;
                }
            }""",
            {
                "wifi": wifi_list,
                "lte": lte_list,
                "watchKeys": watch_keys,
                "simNow": sim_now,
                "hoverKey": hover_key,
                "pinnedKey": pinned_key,
            },
        )

    def test_six_clustered_watched_24ghz_emitters_layering_and_anchors(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            wifi = [
                {"bssid": "aa:bb:cc:00:00:01", "ssid": "CORP_ALPHA", "mhz": 2437, "chan": 6, "rssi": -15},
                {"bssid": "aa:bb:cc:00:00:02", "ssid": "CORP_BRAVO", "mhz": 2439, "chan": 6, "rssi": -20},
                {"bssid": "aa:bb:cc:00:00:03", "ssid": "CORP_CHARL", "mhz": 2441, "chan": 7, "rssi": -24},
                {"bssid": "aa:bb:cc:00:00:04", "ssid": "CORP_DELTA", "mhz": 2443, "chan": 7, "rssi": -29},
                {"bssid": "aa:bb:cc:00:00:05", "ssid": "CORP_ECHO1", "mhz": 2445, "chan": 8, "rssi": -33},
                {"bssid": "aa:bb:cc:00:00:06", "ssid": "CORP_FOXTR", "mhz": 2447, "chan": 8, "rssi": -38},
            ]
            watch_keys = ["w:" + w["bssid"] for w in wifi]
            trace = self._trace_frame(page, wifi, [], watch_keys)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            stems = trace["stems"]
            diamonds = trace["diamonds"]
            boxes = trace["boxes"]

            self.assertGreaterEqual(len(boxes), 5, "At least 5 watched [LOCK] boxes must fit cleanly in Band B")
            self.assertLessEqual(len(boxes), 6)
            self.assertEqual(len(diamonds), 6, "All 6 hot peak diamonds must be drawn")
            self.assertEqual(len(stems), len(boxes), "Each placed box must have a leader stem")

            # 1. Three-pass draw order: stems < diamonds < boxes (zero stems over boxes)
            self.assertLess(
                max(s["seq"] for s in stems),
                min(d["seq"] for d in diamonds),
                "All leader stems must draw before any peak diamond",
            )
            self.assertLess(
                max(d["seq"] for d in diamonds),
                min(b["seq"] for b in boxes),
                "All peak diamonds must draw before any callout box",
            )
            self.assertEqual(
                trace["dashAfterLastStem"],
                [],
                "setLineDash must be restored to solid ([]) after the stem pass",
            )

            # 2. Zero pierced diamonds (own AND sibling) + adaptive anchors + zero stem crossings + Band B clamp
            plot = trace["plot"]
            p_w = plot["pR"] - plot["pL"]
            bd1 = plot["pL"] + (30.0 / 119.0) * p_w
            bd2 = plot["pL"] + (70.0 / 119.0) * p_w
            pierced = 0
            for idx in range(len(stems)):
                stem = stems[idx]
                diam = diamonds[idx]
                box = boxes[idx]
                self.assertGreaterEqual(box["x"], bd1, "Band B box must not cross bd1 into Band A")
                self.assertLessEqual(box["x"] + box["w"], bd2, "Band B box must not cross bd2 into Band C")
                mid_y = box["y"] + 14.0
                start_x, start_y = stem["pts"][0]
                if mid_y < diam["cy"] - 5.0:
                    self.assertAlmostEqual(start_y, diam["cy"] - 5.0, places=2)
                elif mid_y > diam["cy"] + 5.0:
                    self.assertAlmostEqual(start_y, diam["cy"] + 5.0, places=2)
                else:
                    self.assertAlmostEqual(start_y, diam["cy"], places=2)
                    self.assertAlmostEqual(abs(start_x - diam["cx"]), 5.0, places=2)

                for j in range(len(stem["pts"]) - 1):
                    x1, y1 = stem["pts"][j]
                    x2, y2 = stem["pts"][j + 1]
                    for d_other in diamonds:
                        if _segment_pierces_diamond(x1, y1, x2, y2, d_other["cx"], d_other["cy"]):
                            pierced += 1
            self.assertEqual(pierced, 0, "Zero leader stems may pierce any peak diamond")

            for i in range(len(stems)):
                for j in range(i + 1, len(stems)):
                    for s1 in range(len(stems[i]["pts"]) - 1):
                        ax, ay = stems[i]["pts"][s1]
                        bx, by = stems[i]["pts"][s1 + 1]
                        for s2 in range(len(stems[j]["pts"]) - 1):
                            cx, cy = stems[j]["pts"][s2]
                            dx, dy = stems[j]["pts"][s2 + 1]
                            self.assertFalse(
                                _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy),
                                f"Leader stems {i} and {j} intersect",
                            )

            if len(boxes) < 6:
                self.assertIsNotNone(trace["overflowPill"])
                self.assertEqual(trace["overflowPill"]["label"], f"+{6 - len(boxes)} LOCK")

            # 3. Zero occluded peak markers
            occluded = 0
            for b in boxes:
                b_rect = (b["x"] - 1.5, b["y"] - 1.5, b["x"] + b["w"] + 1.5, b["y"] + b["h"] + 1.5)
                for d in diamonds:
                    d_rect = (d["cx"] - 5.0, d["cy"] - 5.0, d["cx"] + 5.0, d["cy"] + 5.0)
                    if _rects_overlap(b_rect, d_rect):
                        occluded += 1
            self.assertEqual(occluded, 0, "Zero callout boxes may occlude any peak diamond")

            # 4. Zero overlapping callout boxes
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    a = (boxes[i]["x"], boxes[i]["y"], boxes[i]["x"] + boxes[i]["w"], boxes[i]["y"] + boxes[i]["h"])
                    b = (boxes[j]["x"], boxes[j]["y"], boxes[j]["x"] + boxes[j]["w"], boxes[j]["y"] + boxes[j]["h"])
                    self.assertFalse(_rects_overlap(a, b), f"Callout boxes {i} and {j} overlap")
        finally:
            ctx.close()

    def test_level_diamond_side_vertex_and_edge_clamping(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            # Scenario A: 3 clustered emitters at same channel so the 3rd box lands on lane 2 (topLaneY + 36),
            # with the 3rd emitter's RSSI chosen from the live responsive HUD_SCOPE_PLOT so ey ~= lane2 midY.
            plot = page.evaluate("() => ({baseNear: HUD_SCOPE_PLOT.baseNear, peakH: HUD_SCOPE_PLOT.peakH})")
            top_lane_y = max(30.0, min(34.0, (plot["baseNear"] - plot["peakH"]) - 34.0))
            lane2_mid_y = top_lane_y + 36.0 + 14.0
            target_amp = (plot["baseNear"] - lane2_mid_y) * 100.0 / plot["peakH"]
            lvl_rssi = max(-105, min(-14, int(round(target_amp - 110.0))))
            wifi_level = [
                {"bssid": "aa:bb:cc:11:00:01", "ssid": "LVL_ONE", "mhz": 2435, "chan": 6, "rssi": -10},
                {"bssid": "aa:bb:cc:11:00:02", "ssid": "LVL_TWO", "mhz": 2405, "chan": 1, "rssi": -12},
                {"bssid": "aa:bb:cc:11:00:03", "ssid": "LVL_THR", "mhz": 2437, "chan": 6, "rssi": lvl_rssi},
            ]
            trace_lvl = self._trace_frame(page, wifi_level, [], ["w:" + w["bssid"] for w in wifi_level])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(trace_lvl["stems"]), 3)
            found_side_anchor = False
            for idx in range(3):
                stem = trace_lvl["stems"][idx]
                diam = trace_lvl["diamonds"][idx]
                box = trace_lvl["boxes"][idx]
                mid_y = box["y"] + 14.0
                if diam["cy"] - 5.0 <= mid_y <= diam["cy"] + 5.0:
                    found_side_anchor = True
                    start_x, start_y = stem["pts"][0]
                    self.assertAlmostEqual(start_y, diam["cy"], places=2)
                    self.assertAlmostEqual(abs(start_x - diam["cx"]), 5.0, places=2)
                for j in range(len(stem["pts"]) - 1):
                    self.assertFalse(
                        _segment_pierces_diamond(
                            stem["pts"][j][0], stem["pts"][j][1],
                            stem["pts"][j + 1][0], stem["pts"][j + 1][1],
                            diam["cx"], diam["cy"],
                        )
                    )
            self.assertTrue(
                found_side_anchor,
                "Expected at least one stacked box with midY within [ey-5, ey+5] using side-vertex anchor",
            )

            # Scenario B: Horizontal clamping near pR (5880 MHz) where a blocker forces the 5880 MHz
            # emitter onto its clamped alternate slot tx=pR-tw-rInset so px lies inside [tx, tx+tw].
            edge_cfg = page.evaluate("""() => {
                var pL = HUD_SCOPE_PLOT.pL, pR = HUD_SCOPE_PLOT.pR, pW = pR - pL;
                var rInset = (HUD_SCOPE_PLOT.W < 480) ? 8 : 24;
                var c = document.getElementById("hudScopeC");
                var ctx = c.getContext("2d");
                ctx.font = "700 10px 'JetBrains Mono',monospace";
                var measW = Math.ceil(ctx.measureText("[LOCK] EDGE_BLK").width) + 14;
                var vpCap = Math.max(96, Math.floor(pW * 0.44));
                var maxTw = Math.min(160, Math.max(96, Math.min(pW - rInset - 16, vpCap)));
                var tw = Math.max(Math.min(64, Math.max(48, pW - rInset - 16)), Math.min(maxTw, measW));
                var hiBin = hudMapBin(5880, "wifi");
                var hiX = pL + (hiBin / (HUD_BINS - 1)) * pW;
                var primBoxL = hiX - tw - 12 - 6;
                var altBoxL = (pR - tw - rInset) - 6;
                var targetBoxR = (primBoxL + altBoxL) / 2;
                var blkX = targetBoxR - tw - 18;
                var blkBin = Math.max(1, Math.min(HUD_BINS - 2, Math.round(((blkX - pL) / pW) * (HUD_BINS - 1))));
                return { blkMhz: Math.round(SPEC_PROJ.binToMhz(blkBin)) };
            }""")
            wifi_edge = [
                {"bssid": "aa:bb:cc:22:00:01", "ssid": "EDGE_BLK", "mhz": edge_cfg["blkMhz"], "chan": 100, "rssi": -10},
                {"bssid": "aa:bb:cc:22:00:02", "ssid": "EDGE_HI1", "mhz": 5880, "chan": 177, "rssi": -45},
                {"bssid": "aa:bb:cc:22:00:03", "ssid": "EDGE_HI2", "mhz": 5880, "chan": 177, "rssi": -60},
            ]
            trace_edge = self._trace_frame(page, wifi_edge, [], ["w:" + w["bssid"] for w in wifi_edge])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(trace_edge["boxes"]), 3)
            self.assertEqual(len(trace_edge["diamonds"]), 3)

            clamped_found = False
            for idx in range(len(trace_edge["boxes"])):
                box = trace_edge["boxes"][idx]
                diam = trace_edge["diamonds"][idx]
                stem = trace_edge["stems"][idx]
                if box["x"] <= diam["cx"] <= box["x"] + box["w"]:
                    clamped_found = True
                    # Pure vertical stem terminating at top (box.y) or bottom (box.y + 28) edge
                    self.assertEqual(len(stem["pts"]), 2)
                    end_y = stem["pts"][1][1]
                    self.assertIn(round(end_y), (round(box["y"]), round(box["y"] + 28)))
                for j in range(len(stem["pts"]) - 1):
                    self.assertFalse(
                        _segment_pierces_diamond(
                            stem["pts"][j][0], stem["pts"][j][1],
                            stem["pts"][j + 1][0], stem["pts"][j + 1][1],
                            diam["cx"], diam["cy"],
                        )
                    )
            self.assertTrue(clamped_found, "Expected horizontal clamping near pR with px inside [tx, tx+tw]")
        finally:
            ctx.close()

    def test_responsive_strong_emitters_anchor_on_peak_and_clear_top_gridline(self):
        viewports = [
            (1920, 1080),
            (1280, 800),
            (1024, 768),
            (390, 844),
        ]
        wifi = [
            {"bssid": "aa:bb:cc:33:00:01", "ssid": "STRONG_12", "mhz": 2412, "chan": 1, "rssi": -12},
            {"bssid": "aa:bb:cc:33:00:02", "ssid": "STRONG_20", "mhz": 2462, "chan": 11, "rssi": -20},
            {"bssid": "aa:bb:cc:33:00:03", "ssid": "STRONG_25", "mhz": 5180, "chan": 36, "rssi": -25},
            {"bssid": "aa:bb:cc:33:00:04", "ssid": "STRONG_45", "mhz": 5745, "chan": 149, "rssi": -45},
        ]
        watch_keys = ["w:aa:bb:cc:33:00:01", "w:aa:bb:cc:33:00:03"]

        for width, height in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                ctx, page, errors = self._open_hud_page(viewport={"width": width, "height": height})
                try:
                    trace = self._trace_frame(page, wifi, [], watch_keys)
                    self.assertEqual(errors, [], f"Unexpected page errors at {width}x{height}: {errors}")

                    plot = trace["plot"]
                    top_y = plot["topY"]
                    if (width, height) == (1920, 1080):
                        self.assertEqual(plot["baseNear"], 304)
                        self.assertEqual(plot["peakH"], 236)
                        self.assertEqual(top_y, 68)
                    else:
                        self.assertEqual(top_y, 66)

                    markers = trace["diamonds"] + trace["squares"]
                    self.assertEqual(len(markers), len(trace["peaks"]), f"Every active peak must render a marker at {width}x{height}")
                    expected_boxes = 2 if width < 480 else 4
                    self.assertEqual(len(trace["boxes"]), expected_boxes, f"Expected {expected_boxes} boxes at {width}x{height}")

                    # Every drawn marker (hot diamond or standard square) must sit at 0px offset from true py
                    for marker in markers:
                        matched = min(trace["peaks"], key=lambda p: abs(p["x"] - marker["cx"]))
                        self.assertLess(abs(matched["x"] - marker["cx"]), 0.5)
                        self.assertAlmostEqual(
                            marker["cy"],
                            matched["y"],
                            places=4,
                            msg=f"Marker detached from peak py at {width}x{height} for {matched['id']}",
                        )

                    # Every top-lane callout box must stay clear of the -10 dBm gridline and below the frequency chip
                    top_boxes = [b for b in trace["boxes"] if b["y"] <= 34]
                    self.assertGreater(len(top_boxes), 0, f"Expected top-lane callouts at {width}x{height}")
                    for box in top_boxes:
                        self.assertGreaterEqual(box["y"], 30)
                        self.assertLess(
                            box["y"] + box["h"],
                            top_y,
                            f"Top-lane callout overlaps -10 dBm gridline (topY={top_y}) at {width}x{height}",
                        )
                finally:
                    ctx.close()

    def test_saturated_signal_and_custom_low_top_y_edge_cases(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            # 1. Signal above -10 dBm saturates amp at 100 -> py == topY with 0px offset
            wifi_sat = [
                {"bssid": "aa:bb:cc:44:00:01", "ssid": "SAT_EMIT", "mhz": 2437, "chan": 6, "rssi": -4},
            ]
            trace_sat = self._trace_frame(page, wifi_sat, [], ["w:aa:bb:cc:44:00:01"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(trace_sat["diamonds"]), 1)
            self.assertEqual(len(trace_sat["boxes"]), 1)
            self.assertAlmostEqual(trace_sat["peaks"][0]["y"], trace_sat["plot"]["topY"], places=4)
            self.assertAlmostEqual(trace_sat["diamonds"][0]["cy"], trace_sat["peaks"][0]["y"], places=4)
            self.assertLess(trace_sat["boxes"][0]["y"] + trace_sat["boxes"][0]["h"], trace_sat["plot"]["topY"])

            # 2. Custom HUD_SCOPE_PLOT with topY < 64 clamps topLaneY at 30px while keeping marker on py
            page.evaluate("""() => {
                window.HUD_SCOPE_PLOT.baseNear = 150;
                window.HUD_SCOPE_PLOT.peakH = 100;
            }""")
            trace_low = self._trace_frame(page, wifi_sat, [], ["w:aa:bb:cc:44:00:01"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(trace_low["plot"]["topY"], 50)
            self.assertEqual(len(trace_low["diamonds"]), 1)
            self.assertEqual(len(trace_low["boxes"]), 1)
            self.assertAlmostEqual(trace_low["diamonds"][0]["cy"], 50.0, places=4)
            self.assertEqual(trace_low["boxes"][0]["y"], 30)
        finally:
            ctx.close()

    def test_seven_dense_watched_emitters_across_viewports_and_overflow_pill(self):
        viewports = [
            (1920, 1080),
            (1280, 800),
            (1024, 600),
            (390, 844),
        ]
        wifi = [
            {"bssid": "aa:bb:cc:55:00:01", "ssid": "CORP_CH01", "mhz": 2412, "chan": 1, "rssi": -15},
            {"bssid": "aa:bb:cc:55:00:02", "ssid": "CORP_CH02", "mhz": 2417, "chan": 2, "rssi": -20},
            {"bssid": "aa:bb:cc:55:00:03", "ssid": "CORP_CH03", "mhz": 2422, "chan": 3, "rssi": -25},
            {"bssid": "aa:bb:cc:55:00:04", "ssid": "CORP_CH04", "mhz": 2427, "chan": 4, "rssi": -30},
            {"bssid": "aa:bb:cc:55:00:05", "ssid": "CORP_CH05", "mhz": 2432, "chan": 5, "rssi": -35},
            {"bssid": "aa:bb:cc:55:00:06", "ssid": "CORP_CH06", "mhz": 2437, "chan": 6, "rssi": -40},
            {"bssid": "aa:bb:cc:55:00:07", "ssid": "CORP_CH07", "mhz": 2442, "chan": 7, "rssi": -45},
        ]
        watch_keys = ["w:" + w["bssid"] for w in wifi]
        # Timestamp where sweeping cursor ((now * 0.07) % 1) ~= 0.985 (right edge near overflow pill)
        right_edge_now = 1766000014071

        for width, height in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                ctx, page, errors = self._open_hud_page(viewport={"width": width, "height": height})
                try:
                    for sim_now in (1766000000000, right_edge_now):
                        trace = self._trace_frame(page, wifi, [], watch_keys, sim_now=sim_now)
                        self.assertEqual(errors, [], f"Unexpected page errors at {width}x{height}: {errors}")

                        stems = trace["stems"]
                        diamonds = trace["diamonds"]
                        boxes = trace["boxes"]
                        pills = trace["pills"]
                        freq_chips = trace["freqChips"]
                        texts = trace["texts"]

                        # Every watched emitter in peaks must draw a magenta peak diamond in Pass 2
                        self.assertEqual(len(trace["peaks"]), 7)
                        self.assertEqual(
                            len(diamonds),
                            7,
                            f"All 7 watched emitters must render peak diamonds at {width}x{height}",
                        )
                        self.assertEqual(len(stems), len(boxes))
                        self.assertGreaterEqual(len(boxes), 1)
                        self.assertLessEqual(len(boxes), 6)

                        # Three-pass draw order preserved
                        self.assertLess(max(s["seq"] for s in stems), min(d["seq"] for d in diamonds))
                        self.assertLess(max(d["seq"] for d in diamonds), min(b["seq"] for b in boxes))
                        self.assertEqual(trace["dashAfterLastStem"], [])

                        # Zero overlapping callout boxes
                        for i in range(len(boxes)):
                            for j in range(i + 1, len(boxes)):
                                a = (
                                    boxes[i]["x"] - 1.5,
                                    boxes[i]["y"] - 1.5,
                                    boxes[i]["x"] + boxes[i]["w"] + 1.5,
                                    boxes[i]["y"] + boxes[i]["h"] + 1.5,
                                )
                                b = (
                                    boxes[j]["x"] - 1.5,
                                    boxes[j]["y"] - 1.5,
                                    boxes[j]["x"] + boxes[j]["w"] + 1.5,
                                    boxes[j]["y"] + boxes[j]["h"] + 1.5,
                                )
                                self.assertFalse(
                                    _rects_overlap(a, b),
                                    f"Callout boxes {i} and {j} overlap at {width}x{height}",
                                )

                        # Zero occluded peak diamonds (against ALL 7 diamonds)
                        for b in boxes:
                            b_rect = (b["x"] - 1.5, b["y"] - 1.5, b["x"] + b["w"] + 1.5, b["y"] + b["h"] + 1.5)
                            for d in diamonds:
                                d_rect = (d["cx"] - 5.0, d["cy"] - 5.0, d["cx"] + 5.0, d["cy"] + 5.0)
                                self.assertFalse(
                                    _rects_overlap(b_rect, d_rect),
                                    f"Callout box occludes peak diamond at {width}x{height}",
                                )

                        # Zero pierced diamonds by adaptive leader stems
                        for idx in range(len(stems)):
                            stem = stems[idx]
                            diam = diamonds[idx]
                            for j in range(len(stem["pts"]) - 1):
                                self.assertFalse(
                                    _segment_pierces_diamond(
                                        stem["pts"][j][0],
                                        stem["pts"][j][1],
                                        stem["pts"][j + 1][0],
                                        stem["pts"][j + 1][1],
                                        diam["cx"],
                                        diam["cy"],
                                    ),
                                    f"Leader stem {idx} pierces its peak diamond at {width}x{height}",
                                )

                        # Overflow pill must show exact +[N] LOCK and avoid boxes, diamonds, and freq chip
                        expected_overflow = 7 - len(boxes)
                        self.assertGreater(expected_overflow, 0)
                        self.assertEqual(len(pills), 1, f"Expected 1 overflow pill at {width}x{height}")
                        pill = pills[0]
                        pill_rect = (pill["x"], pill["y"], pill["x"] + pill["w"], pill["y"] + pill["h"])
                        expected_label = f"+{expected_overflow} LOCK"
                        pill_texts = [t for t in texts if t["text"] == expected_label]
                        self.assertEqual(
                            len(pill_texts),
                            1,
                            f"Expected overflow pill text '{expected_label}' at {width}x{height}",
                        )
                        self.assertIsNotNone(pill_texts[0]["maxWidth"])
                        self.assertGreater(pill_texts[0]["maxWidth"], 0)
                        self.assertLessEqual(pill_texts[0]["maxWidth"], pill["w"] - 12 + 0.01)

                        for b in boxes:
                            b_rect = (b["x"] - 1.5, b["y"] - 1.5, b["x"] + b["w"] + 1.5, b["y"] + b["h"] + 1.5)
                            self.assertFalse(
                                _rects_overlap(pill_rect, b_rect),
                                f"Overflow pill overlaps callout box at {width}x{height}",
                            )
                        for d in diamonds:
                            d_rect = (d["cx"] - 5.0, d["cy"] - 5.0, d["cx"] + 5.0, d["cy"] + 5.0)
                            self.assertFalse(
                                _rects_overlap(pill_rect, d_rect),
                                f"Overflow pill overlaps peak diamond at {width}x{height}",
                            )
                        self.assertEqual(len(freq_chips), 1)
                        chip = freq_chips[0]
                        chip_rect = (chip["x"], chip["y"], chip["x"] + chip["w"], chip["y"] + chip["h"])
                        self.assertFalse(
                            _rects_overlap(pill_rect, chip_rect),
                            f"Overflow pill overlaps frequency cursor chip at {width}x{height} (sim_now={sim_now})",
                        )

                        # All callout fillText calls must pass positive maxWidth == btw - 14
                        lock_texts = [t for t in texts if t["text"].startswith("[LOCK] ")]
                        dbm_texts = [t for t in texts if t["text"].endswith(" dBm")]
                        self.assertEqual(len(lock_texts), len(boxes))
                        self.assertEqual(len(dbm_texts), len(boxes))
                        for idx, b in enumerate(boxes):
                            expected_mw = max(1, b["w"] - 14)
                            self.assertEqual(lock_texts[idx]["maxWidth"], expected_mw)
                            self.assertEqual(dbm_texts[idx]["maxWidth"], expected_mw)
                finally:
                    ctx.close()

    def test_narrow_96px_callout_maxwidth_clamping(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 390, "height": 844})
        try:
            # Force narrow plot geometry so tw clamps to 96px (pW - rInset - 16 <= 96)
            page.evaluate("""() => {
                window.HUD_SCOPE_PLOT.W = 160;
                window.HUD_SCOPE_PLOT.pL = 44;
                window.HUD_SCOPE_PLOT.pR = 152;
            }""")
            wifi = [
                {"bssid": "aa:bb:cc:66:00:01", "ssid": "CORP-SECURE", "mhz": 2437, "chan": 6, "rssi": -18},
            ]
            trace = self._trace_frame(page, wifi, [], ["w:aa:bb:cc:66:00:01"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(trace["boxes"]), 1)
            box = trace["boxes"][0]
            self.assertEqual(box["w"], 96, "Expected narrow callout width to clamp at 96px")

            tag_texts = [t for t in trace["texts"] if t["text"] == "[LOCK] CORP-SECURE"]
            dbm_texts = [t for t in trace["texts"] if t["text"] == "-18 dBm"]
            self.assertEqual(len(tag_texts), 1)
            self.assertEqual(len(dbm_texts), 1)

            for item in (tag_texts[0], dbm_texts[0]):
                self.assertEqual(item["maxWidth"], 82, "Expected fillText maxWidth = Math.max(1, 96 - 14) = 82")
                self.assertGreaterEqual(item["x"], box["x"] + 7)
                self.assertLessEqual(item["x"] + item["maxWidth"], box["x"] + box["w"] - 7)
        finally:
            ctx.close()

    def test_mobile_two_normal_emitters_adaptive_widths_and_markers(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        try:
            wifi = [
                {"bssid": "aa:bb:cc:77:00:01", "ssid": "CORP-AP-01", "mhz": 2437, "chan": 6, "rssi": -45},
                {"bssid": "aa:bb:cc:77:00:02", "ssid": "LAB-5G", "mhz": 5180, "chan": 36, "rssi": -50},
            ]
            trace = self._trace_frame(page, wifi, [], [])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            boxes = trace["boxes"]
            squares = trace["squares"]
            stems = trace["stems"]
            self.assertEqual(len(boxes), 2, "Both CORP-AP-01 and LAB-5G must render callout boxes on 390x844")
            self.assertEqual(len(squares), 2, "Both normal emitters must render 4x4 white peak squares")
            self.assertEqual(len(stems), 2)

            # Adaptive widths should be compact (< 136px)
            for b in boxes:
                self.assertLess(b["w"], 136)

            # Zero box-box overlap
            a = (boxes[0]["x"], boxes[0]["y"], boxes[0]["x"] + boxes[0]["w"], boxes[0]["y"] + boxes[0]["h"])
            b = (boxes[1]["x"], boxes[1]["y"], boxes[1]["x"] + boxes[1]["w"], boxes[1]["y"] + boxes[1]["h"])
            self.assertFalse(_rects_overlap(a, b), "Callout boxes overlap on 390x844")

            # Zero box-square overlap and zero stem-box overlap
            for i, box in enumerate(boxes):
                b_rect = (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])
                for sq in squares:
                    sq_rect = (sq["cx"] - 2.0, sq["cy"] - 2.0, sq["cx"] + 2.0, sq["cy"] + 2.0)
                    self.assertFalse(_rects_overlap(b_rect, sq_rect), "Callout box overlaps peak square")
                for j, stem in enumerate(stems):
                    if i == j:
                        continue
                    for k in range(len(stem["pts"]) - 1):
                        self.assertFalse(
                            _segment_intersects_rect(
                                stem["pts"][k][0], stem["pts"][k][1],
                                stem["pts"][k + 1][0], stem["pts"][k + 1][1],
                                b_rect,
                            ),
                            "Callout box overlaps sibling leader stem",
                        )
        finally:
            ctx.close()

    def test_mobile_seven_watched_triband_emitters_at_least_two_boxes(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        try:
            lte = [
                {"pci": 101, "earfcn": 1950, "rsrp": -62},
                {"pci": 202, "earfcn": 5110, "rsrp": -68},
            ]
            wifi = [
                {"bssid": "aa:bb:cc:88:00:01", "ssid": "WATCH-1", "mhz": 2412, "chan": 1, "rssi": -22},
                {"bssid": "aa:bb:cc:88:00:02", "ssid": "WATCH-2", "mhz": 2437, "chan": 6, "rssi": -28},
                {"bssid": "aa:bb:cc:88:00:03", "ssid": "WATCH-3", "mhz": 2462, "chan": 11, "rssi": -34},
                {"bssid": "aa:bb:cc:88:00:04", "ssid": "WATCH-4", "mhz": 5180, "chan": 36, "rssi": -30},
                {"bssid": "aa:bb:cc:88:00:05", "ssid": "WATCH-5", "mhz": 5745, "chan": 149, "rssi": -38},
            ]
            watch_keys = ["c:101", "c:202"] + ["w:" + w["bssid"] for w in wifi]
            trace = self._trace_frame(page, wifi, lte, watch_keys)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            boxes = trace["boxes"]
            diamonds = trace["diamonds"]
            stems = trace["stems"]
            self.assertEqual(len(diamonds), 7, "All 7 watched tri-band emitters must render magenta diamonds")
            self.assertGreaterEqual(len(boxes), 2, "At least 2 [LOCK] boxes must fit on 390x844 DPR 2")
            self.assertEqual(len(stems), len(boxes))

            overflow = 7 - len(boxes)
            self.assertLessEqual(overflow, 5, "Overflow pill must report +5 LOCK or fewer")
            pill_texts = [t for t in trace["texts"] if t["text"] == f"+{overflow} LOCK"]
            self.assertEqual(len(pill_texts), 1)

            for i in range(len(boxes)):
                bi = (boxes[i]["x"] - 1.5, boxes[i]["y"] - 1.5, boxes[i]["x"] + boxes[i]["w"] + 1.5, boxes[i]["y"] + boxes[i]["h"] + 1.5)
                for j in range(i + 1, len(boxes)):
                    bj = (boxes[j]["x"] - 1.5, boxes[j]["y"] - 1.5, boxes[j]["x"] + boxes[j]["w"] + 1.5, boxes[j]["y"] + boxes[j]["h"] + 1.5)
                    self.assertFalse(_rects_overlap(bi, bj))
                for d in diamonds:
                    d_rect = (d["cx"] - 5.0, d["cy"] - 5.0, d["cx"] + 5.0, d["cy"] + 5.0)
                    self.assertFalse(_rects_overlap(bi, d_rect))
        finally:
            ctx.close()

    def test_tablet_seven_watched_and_three_unwatched_zero_stem_and_peak_overlaps(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800}, device_scale_factor=2)
        try:
            wifi = [
                {"bssid": "aa:bb:cc:99:00:01", "ssid": "WATCH-1", "mhz": 2412, "chan": 1, "rssi": -18},
                {"bssid": "aa:bb:cc:99:00:02", "ssid": "WATCH-2", "mhz": 2422, "chan": 3, "rssi": -24},
                {"bssid": "aa:bb:cc:99:00:03", "ssid": "WATCH-3", "mhz": 2437, "chan": 6, "rssi": -30},
                {"bssid": "aa:bb:cc:99:00:04", "ssid": "WATCH-4", "mhz": 2447, "chan": 8, "rssi": -36},
                {"bssid": "aa:bb:cc:99:00:05", "ssid": "WATCH-5", "mhz": 2462, "chan": 11, "rssi": -42},
                {"bssid": "aa:bb:cc:99:00:06", "ssid": "WATCH-6", "mhz": 5180, "chan": 36, "rssi": -26},
                {"bssid": "aa:bb:cc:99:00:07", "ssid": "WATCH-7", "mhz": 5745, "chan": 149, "rssi": -48},
                {"bssid": "aa:bb:cc:99:01:01", "ssid": "OFFICE-2G", "mhz": 2442, "chan": 7, "rssi": -52},
                {"bssid": "aa:bb:cc:99:01:02", "ssid": "OFFICE-5G", "mhz": 5240, "chan": 48, "rssi": -52},
                {"bssid": "aa:bb:cc:99:01:03", "ssid": "GUEST-5G", "mhz": 5805, "chan": 161, "rssi": -52},
            ]
            watch_keys = ["w:" + w["bssid"] for w in wifi[:7]]
            trace = self._trace_frame(page, wifi, [], watch_keys)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            boxes = trace["boxes"]
            stems = trace["stems"]
            diamonds = trace["diamonds"]
            squares = trace["squares"]

            self.assertEqual(len(diamonds), 7, "All 7 watched emitters must render magenta diamonds")
            self.assertEqual(len(squares), 3, "All 3 unwatched emitters must render 4x4 white peak squares")
            self.assertEqual(len(stems), len(boxes))
            self.assertGreaterEqual(len(boxes), 6)

            stem_box_overlaps = 0
            for i, box in enumerate(boxes):
                pad = 1.5 if box["hot"] else 0.0
                b_rect = (box["x"] - pad, box["y"] - pad, box["x"] + box["w"] + pad, box["y"] + box["h"] + pad)
                for j, stem in enumerate(stems):
                    if i == j:
                        continue
                    for k in range(len(stem["pts"]) - 1):
                        if _segment_intersects_rect(
                            stem["pts"][k][0], stem["pts"][k][1],
                            stem["pts"][k + 1][0], stem["pts"][k + 1][1],
                            b_rect,
                        ):
                            stem_box_overlaps += 1
            self.assertEqual(stem_box_overlaps, 0, "Zero callout boxes may overlap sibling leader stems")

            peak_tip_overlaps = 0
            for box in boxes:
                pad = 1.5 if box["hot"] else 0.0
                b_rect = (box["x"] - pad, box["y"] - pad, box["x"] + box["w"] + pad, box["y"] + box["h"] + pad)
                for d in diamonds:
                    d_rect = (d["cx"] - 5.0, d["cy"] - 5.0, d["cx"] + 5.0, d["cy"] + 5.0)
                    if _rects_overlap(b_rect, d_rect):
                        peak_tip_overlaps += 1
                for sq in squares:
                    sq_rect = (sq["cx"] - 2.0, sq["cy"] - 2.0, sq["cx"] + 2.0, sq["cy"] + 2.0)
                    if _rects_overlap(b_rect, sq_rect):
                        peak_tip_overlaps += 1
            self.assertEqual(peak_tip_overlaps, 0, "Zero callout boxes may overlap watched diamonds or unwatched peak tips")
        finally:
            ctx.close()

    def test_non_hot_hidden_ssid_renders_peak_square_without_callout_slot(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 1280, "height": 800})
        try:
            wifi = [
                {"bssid": "aa:bb:cc:aa:00:01", "ssid": "<hidden>", "mhz": 2437, "chan": 6, "rssi": -42},
                {"bssid": "aa:bb:cc:aa:00:02", "ssid": "", "mhz": 5180, "chan": 36, "rssi": -46},
                {"bssid": "aa:bb:cc:aa:00:03", "ssid": "CORP-AP", "mhz": 2412, "chan": 1, "rssi": -50},
                {"bssid": "aa:bb:cc:aa:00:04", "ssid": "LAB-5G", "mhz": 5745, "chan": 149, "rssi": -54},
            ]
            trace = self._trace_frame(page, wifi, [], [])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            self.assertEqual(len(trace["peaks"]), 4)
            self.assertEqual(len(trace["squares"]), 4, "Every non-hot peak including <hidden> and empty SSID must render a 4x4 square")
            self.assertEqual(len(trace["diamonds"]), 0)
            self.assertEqual(len(trace["boxes"]), 2, "Non-hot hidden emitters must not consume callout box slots")

            box_texts = [t["text"] for t in trace["texts"]]
            self.assertFalse(any("<hidden>" in txt for txt in box_texts))

            # Verify each hidden peak has a matching 4x4 square at its exact peak coordinates
            for skey in ("w:aa:bb:cc:aa:00:01", "w:aa:bb:cc:aa:00:02"):
                pk = next(p for p in trace["peaks"] if p["skey"] == skey)
                matched_sq = [
                    sq for sq in trace["squares"]
                    if abs(sq["cx"] - pk["x"]) < 0.5 and abs(sq["cy"] - pk["ey"]) < 0.5
                ]
                self.assertEqual(len(matched_sq), 1, f"Expected 4x4 peak square for {skey}")

            # Verify markerBoxes collision registration prevents callout boxes from occluding hidden squares
            for box in trace["boxes"]:
                b_rect = (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])
                for sq in trace["squares"]:
                    sq_rect = (sq["cx"] - 2.0, sq["cy"] - 2.0, sq["cx"] + 2.0, sq["cy"] + 2.0)
                    self.assertFalse(_rects_overlap(b_rect, sq_rect), "Callout box must not occlude hidden peak square")

            # Hovering the <hidden> emitter promotes it to a hot diamond + 9px cyan focus ring
            hover_trace = self._trace_frame(page, wifi, [], [], hover_key="w:aa:bb:cc:aa:00:01")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(hover_trace["squares"]), 3)
            self.assertEqual(len(hover_trace["diamonds"]), 1)
            self.assertEqual(len(hover_trace["focusRings"]), 1)
            self.assertAlmostEqual(hover_trace["focusRings"][0]["r"], 9.0, places=2)
            self.assertAlmostEqual(hover_trace["focusRings"][0]["lineWidth"], 1.5, places=2)
        finally:
            ctx.close()

    def test_unplaced_hovered_unwatched_peak_renders_diamond_and_focus_ring(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 420, "height": 800})
        try:
            # Top-row -10 dBm watched peaks across all 3 bands have markerBoxes reaching topLaneY (66-6=60 < 62),
            # and dense lower-row peaks fill all remaining vertical lanes so callout placement fails (overlap=true).
            lte = [
                {"pci": 101, "earfcn": 500, "rsrp": -10},
                {"pci": 102, "earfcn": 500, "rsrp": -35},
                {"pci": 103, "earfcn": 500, "rsrp": -60},
                {"pci": 104, "earfcn": 500, "rsrp": -85},
                {"pci": 201, "earfcn": 5110, "rsrp": -10},
                {"pci": 202, "earfcn": 5110, "rsrp": -35},
                {"pci": 203, "earfcn": 5110, "rsrp": -60},
                {"pci": 204, "earfcn": 5110, "rsrp": -85},
            ]
            wifi = [
                {"bssid": f"aa:bb:cc:bb:00:{idx:02x}", "ssid": f"AP_{idx:02d}", "mhz": mhz, "chan": 6, "rssi": rssi}
                for idx, (mhz, rssi) in enumerate([
                    (2412, -10), (2437, -10), (2462, -10),
                    (5180, -10), (5500, -10), (5825, -10),
                    (2412, -35), (2437, -35), (2462, -35),
                    (5180, -35), (5500, -35), (5825, -35),
                    (2412, -60), (2437, -60), (2462, -60),
                    (5180, -60), (5500, -60), (5825, -60),
                    (2412, -85), (2437, -85), (2462, -85),
                    (5180, -85), (5500, -85), (5825, -85),
                ])
            ]
            # Make all top-row peaks watched EXCEPT AP_01 (2437 MHz, -10 dBm), which is hovered & unwatched
            watch_keys = [
                "c:101", "c:201",
                "w:aa:bb:cc:bb:00:00",
                "w:aa:bb:cc:bb:00:02",
                "w:aa:bb:cc:bb:00:03",
                "w:aa:bb:cc:bb:00:04",
                "w:aa:bb:cc:bb:00:05",
            ]
            hover_key = "w:aa:bb:cc:bb:00:01"
            trace = self._trace_frame(page, wifi, lte, watch_keys, hover_key=hover_key)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            hovered_pk = next(p for p in trace["peaks"] if p["skey"] == hover_key)
            self.assertTrue(hovered_pk["hot"] and hovered_pk["hovered"] and not hovered_pk["watched"])
            # Confirm the hovered unwatched peak's callout box was NOT placed
            self.assertFalse(
                any("[LOCK] AP_01" in t["text"] for t in trace["texts"]),
                "Expected hovered unwatched peak to be unplaced in dense 420x800 plot",
            )
            # Pass 2 Loop 3 must render its magenta diamond and 9px cyan focus ring (lineWidth 1.5)
            matched_diamonds = [
                d for d in trace["diamonds"]
                if abs(d["cx"] - hovered_pk["x"]) < 0.5 and abs(d["cy"] - hovered_pk["ey"]) < 0.5
            ]
            self.assertEqual(len(matched_diamonds), 1, "Unplaced hovered unwatched peak must render a magenta diamond")
            self.assertEqual(len(trace["focusRings"]), 1, "Unplaced hovered unwatched peak must render a 9px cyan focus ring")
            self.assertAlmostEqual(trace["focusRings"][0]["cx"], hovered_pk["x"], places=2)
            self.assertAlmostEqual(trace["focusRings"][0]["cy"], hovered_pk["ey"], places=2)
            self.assertAlmostEqual(trace["focusRings"][0]["r"], 9.0, places=2)
            self.assertAlmostEqual(trace["focusRings"][0]["lineWidth"], 1.5, places=2)
            # Unwatched peak must NEVER enter HUD_OVERFLOW_PILL
            self.assertIsNotNone(trace["overflowPill"])
            self.assertNotIn(hover_key, trace["overflowPill"]["keys"])
            self.assertEqual(sorted(trace["overflowPill"]["keys"]), sorted(watch_keys))
        finally:
            ctx.close()

    def test_unplaced_focused_watched_peak_renders_diamond_and_focus_ring(self):
        ctx, page, errors = self._open_hud_page(viewport={"width": 420, "height": 800})
        try:
            lte = [
                {"pci": 101, "earfcn": 500, "rsrp": -10},
                {"pci": 102, "earfcn": 500, "rsrp": -35},
                {"pci": 103, "earfcn": 500, "rsrp": -60},
                {"pci": 104, "earfcn": 500, "rsrp": -85},
                {"pci": 201, "earfcn": 5110, "rsrp": -10},
                {"pci": 202, "earfcn": 5110, "rsrp": -35},
                {"pci": 203, "earfcn": 5110, "rsrp": -60},
                {"pci": 204, "earfcn": 5110, "rsrp": -85},
            ]
            wifi = [
                {"bssid": f"aa:bb:cc:cc:00:{idx:02x}", "ssid": f"WP_{idx:02d}", "mhz": mhz, "chan": 6, "rssi": rssi}
                for idx, (mhz, rssi) in enumerate([
                    (2412, -10), (2437, -10), (2462, -10),
                    (5180, -10), (5500, -10), (5825, -10),
                    (2412, -35), (2437, -35), (2462, -35),
                    (5180, -35), (5500, -35), (5825, -35),
                    (2412, -60), (2437, -60), (2462, -60),
                    (5180, -60), (5500, -60), (5825, -60),
                    (2412, -85), (2437, -85), (2462, -85),
                    (5180, -85), (5500, -85), (5825, -85),
                ])
            ]
            watch_keys = [
                "c:101", "c:201",
                "w:aa:bb:cc:cc:00:00",
                "w:aa:bb:cc:cc:00:01",
                "w:aa:bb:cc:cc:00:02",
                "w:aa:bb:cc:cc:00:03",
                "w:aa:bb:cc:cc:00:04",
                "w:aa:bb:cc:cc:00:05",
            ]

            # Case 1: unplaced hovered watched peak -> 9px cyan focus ring with lineWidth 1.5
            trace_hover = self._trace_frame(page, wifi, lte, watch_keys, hover_key="w:aa:bb:cc:cc:00:01")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            hovered_pk = next(p for p in trace_hover["peaks"] if p["skey"] == "w:aa:bb:cc:cc:00:01")
            self.assertFalse(
                any("[LOCK] WP_01" in t["text"] for t in trace_hover["texts"]),
                "Expected hovered watched peak to be unplaced in dense 420x800 plot",
            )
            self.assertEqual(len(trace_hover["diamonds"]), len(watch_keys), "All watched peaks must render magenta diamonds")
            self.assertEqual(len(trace_hover["focusRings"]), 1, "Unplaced hovered watched peak must render a 9px cyan focus ring")
            self.assertAlmostEqual(trace_hover["focusRings"][0]["cx"], hovered_pk["x"], places=2)
            self.assertAlmostEqual(trace_hover["focusRings"][0]["cy"], hovered_pk["ey"], places=2)
            self.assertAlmostEqual(trace_hover["focusRings"][0]["lineWidth"], 1.5, places=2)
            self.assertIsNotNone(trace_hover["overflowPill"])
            self.assertEqual(sorted(trace_hover["overflowPill"]["keys"]), sorted(watch_keys))

            # Case 2: unplaced pinned watched peak -> 9px cyan focus ring with lineWidth 2
            trace_pin = self._trace_frame(page, wifi, lte, watch_keys, pinned_key="w:aa:bb:cc:cc:00:02")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            pinned_pk = next(p for p in trace_pin["peaks"] if p["skey"] == "w:aa:bb:cc:cc:00:02")
            self.assertFalse(
                any("[LOCK] WP_02" in t["text"] for t in trace_pin["texts"]),
                "Expected pinned watched peak to be unplaced in dense 420x800 plot",
            )
            self.assertEqual(len(trace_pin["diamonds"]), len(watch_keys), "All watched peaks must render magenta diamonds")
            self.assertEqual(len(trace_pin["focusRings"]), 1, "Unplaced pinned watched peak must render a 9px cyan focus ring")
            self.assertAlmostEqual(trace_pin["focusRings"][0]["cx"], pinned_pk["x"], places=2)
            self.assertAlmostEqual(trace_pin["focusRings"][0]["cy"], pinned_pk["ey"], places=2)
            self.assertAlmostEqual(trace_pin["focusRings"][0]["lineWidth"], 2.0, places=2)
        finally:
            ctx.close()

    def _assert_zero_band_marker_stem_violations(self, trace, ctx_label):
        plot = trace["plot"]
        boxes = trace["boxes"]
        stems = trace["stems"]
        diamonds = trace["diamonds"]
        squares = trace["squares"]
        self.assertEqual(len(stems), len(boxes), f"Stem/box count mismatch ({ctx_label})")

        # Match each stem to its anchor marker (diamond or square)
        all_markers = [
            {"cx": d["cx"], "cy": d["cy"], "kind": "diamond", "radius": 5.0}
            for d in diamonds
        ] + [
            {"cx": s["cx"], "cy": s["cy"], "kind": "square", "radius": 2.0}
            for s in squares
        ]
        for idx, (stem, box) in enumerate(zip(stems, boxes)):
            sx, sy = stem["pts"][0]
            own_m = min(all_markers, key=lambda m: (m["cx"] - sx) ** 2 + (m["cy"] - sy) ** 2)
            band_id, b_left, b_right = _band_bounds_for_x(own_m["cx"], plot)
            if (b_right - b_left) >= (box["w"] + 6.0):
                self.assertGreaterEqual(
                    box["x"],
                    b_left - 0.01,
                    f"Box {idx} in Band {band_id} crossed left divider ({ctx_label})",
                )
                self.assertLessEqual(
                    box["x"] + box["w"],
                    b_right + 0.01,
                    f"Box {idx} in Band {band_id} crossed right divider ({ctx_label})",
                )
            for j in range(len(stem["pts"]) - 1):
                x1, y1 = stem["pts"][j]
                x2, y2 = stem["pts"][j + 1]
                for m in all_markers:
                    if m is own_m:
                        continue
                    if m["kind"] == "diamond":
                        self.assertFalse(
                            _segment_pierces_diamond(x1, y1, x2, y2, m["cx"], m["cy"]),
                            f"Stem {idx} pierced sibling diamond at ({m['cx']},{m['cy']}) ({ctx_label})",
                        )
                    else:
                        sq_rect = (m["cx"] - 2.0, m["cy"] - 2.0, m["cx"] + 2.0, m["cy"] + 2.0)
                        self.assertFalse(
                            _segment_intersects_rect(x1, y1, x2, y2, sq_rect),
                            f"Stem {idx} pierced sibling square at ({m['cx']},{m['cy']}) ({ctx_label})",
                        )

        # Zero stem-vs-stem crossings
        for i in range(len(stems)):
            for j in range(i + 1, len(stems)):
                for s1 in range(len(stems[i]["pts"]) - 1):
                    ax, ay = stems[i]["pts"][s1]
                    bx, by = stems[i]["pts"][s1 + 1]
                    for s2 in range(len(stems[j]["pts"]) - 1):
                        cx, cy = stems[j]["pts"][s2]
                        dx, dy = stems[j]["pts"][s2 + 1]
                        self.assertFalse(
                            _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy),
                            f"Stems {i} and {j} intersect ({ctx_label})",
                        )

    def test_portrait_800x1280_2x_eight_watched_multiband_clamped_and_overflow(self):
        ctx, page, errors = self._open_hud_page(
            viewport={"width": 800, "height": 1280}, device_scale_factor=2
        )
        try:
            lte = [
                {"pci": 101, "earfcn": 1950, "rsrp": -52},
                {"pci": 202, "earfcn": 5110, "rsrp": -58},
            ]
            wifi = [
                {"bssid": "aa:bb:cc:dd:01:01", "ssid": "CORP_24_A", "mhz": 2412, "chan": 1, "rssi": -22},
                {"bssid": "aa:bb:cc:dd:01:02", "ssid": "CORP_24_B", "mhz": 2437, "chan": 6, "rssi": -28},
                {"bssid": "aa:bb:cc:dd:01:03", "ssid": "CORP_24_C", "mhz": 2462, "chan": 11, "rssi": -34},
                {"bssid": "aa:bb:cc:dd:01:04", "ssid": "CORP_5G_A", "mhz": 5180, "chan": 36, "rssi": -26},
                {"bssid": "aa:bb:cc:dd:01:05", "ssid": "CORP_5G_B", "mhz": 5500, "chan": 100, "rssi": -32},
                {"bssid": "aa:bb:cc:dd:01:06", "ssid": "CORP_5G_C", "mhz": 5745, "chan": 149, "rssi": -38},
            ]
            watch_keys = ["c:101", "c:202"] + ["w:" + w["bssid"] for w in wifi]
            trace = self._trace_frame(page, wifi, lte, watch_keys)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            self.assertEqual(len(trace["diamonds"]), 8, "All 8 watched emitters must draw peak diamonds")
            self.assertGreaterEqual(len(trace["boxes"]), 2)
            self.assertLessEqual(len(trace["boxes"]), 6)
            self._assert_zero_band_marker_stem_violations(trace, "800x1280@2x portrait 8 watched")

            expected_overflow = 8 - len(trace["boxes"])
            self.assertGreater(expected_overflow, 0)
            self.assertIsNotNone(trace["overflowPill"])
            self.assertEqual(trace["overflowPill"]["label"], f"+{expected_overflow} LOCK")
            self.assertEqual(len(trace["pills"]), 1)
        finally:
            ctx.close()

    def test_landscape_1280x800_2x_six_clustered_24ghz_zero_violations(self):
        ctx, page, errors = self._open_hud_page(
            viewport={"width": 1280, "height": 800}, device_scale_factor=2
        )
        try:
            wifi = [
                {"bssid": "aa:bb:cc:ee:00:01", "ssid": "CORP_ALPHA", "mhz": 2437, "chan": 6, "rssi": -15},
                {"bssid": "aa:bb:cc:ee:00:02", "ssid": "CORP_BRAVO", "mhz": 2439, "chan": 6, "rssi": -20},
                {"bssid": "aa:bb:cc:ee:00:03", "ssid": "CORP_CHARL", "mhz": 2441, "chan": 7, "rssi": -24},
                {"bssid": "aa:bb:cc:ee:00:04", "ssid": "CORP_DELTA", "mhz": 2443, "chan": 7, "rssi": -29},
                {"bssid": "aa:bb:cc:ee:00:05", "ssid": "CORP_ECHO1", "mhz": 2445, "chan": 8, "rssi": -33},
                {"bssid": "aa:bb:cc:ee:00:06", "ssid": "CORP_FOXTR", "mhz": 2447, "chan": 8, "rssi": -38},
            ]
            watch_keys = ["w:" + w["bssid"] for w in wifi]
            trace = self._trace_frame(page, wifi, [], watch_keys)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            self.assertEqual(len(trace["diamonds"]), 6, "All 6 watched emitters must draw peak diamonds")
            self.assertGreaterEqual(len(trace["boxes"]), 4)
            self.assertLessEqual(len(trace["boxes"]), 6)
            self._assert_zero_band_marker_stem_violations(trace, "1280x800@2x landscape 6 clustered 2.4GHz")

            if len(trace["boxes"]) < 6:
                expected_overflow = 6 - len(trace["boxes"])
                self.assertIsNotNone(trace["overflowPill"])
                self.assertEqual(trace["overflowPill"]["label"], f"+{expected_overflow} LOCK")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
