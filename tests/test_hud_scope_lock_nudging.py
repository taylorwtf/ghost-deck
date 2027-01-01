"""Regression tests for single-row greedy nudging, compact 128px [LOCK] badges, and distinct hover."""

import functools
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


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestHudScopeLockNudgingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")

    def test_hud_scope_loop_strict_es5_and_acorn(self):
        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\.\.\.", "ES6 spread/rest"),
        ]
        for pat, desc in forbidden:
            self.assertIsNone(
                re.search(pat, self.hud_body),
                f"Found non-ES5 syntax ({desc}) in hudScopeLoop",
            )
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input="function hudScopeLoop()" + self.hud_body,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed:\n{proc.stderr}")

    def test_single_row_nudging_and_distinct_hover_structure(self):
        self.assertIn("topLaneY=30", self.hud_body)
        self.assertIn("maxWatchTw=Math.min(128,", self.hud_body)
        self.assertIn('"[LOCK] "+baseTag.slice(0,8)', self.hud_body)
        self.assertIn("function calloutTier(p)", self.hud_body)
        self.assertIn('x.fillStyle="#0b1628"', self.hud_body)
        self.assertNotIn("hot=(watched||focused)", self.hud_body)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeLockNudgingBrowser(unittest.TestCase):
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
        ctx = self.browser.new_context(viewport=viewport or {"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _trace_scope(self, page, wifi_list, watch_keys, hover_key=None, sim_now=1766000000000):
        return page.evaluate(
            """(cfg) => {
                var origDateNow = Date.now;
                var origPerfNow = performance.now;
                var simNow = cfg.simNow || 1766000000000;
                Date.now = function() { return simNow; };
                performance.now = function() { return simNow; };
                var sc = document.getElementById("hudScopeC");
                var ctx = sc.getContext("2d");
                var orig = {
                    beginPath: ctx.beginPath,
                    moveTo: ctx.moveTo,
                    lineTo: ctx.lineTo,
                    arc: ctx.arc,
                    closePath: ctx.closePath,
                    stroke: ctx.stroke,
                    fill: ctx.fill,
                    fillRect: ctx.fillRect,
                    strokeRect: ctx.strokeRect,
                    fillText: ctx.fillText,
                    setLineDash: ctx.setLineDash
                };
                var seq = 0, curPath = [], curArc = null, curClosed = false, curDash = [];
                var stems = [], diamonds = [], boxes = [], borders = [], texts = [], rings = [];
                try {
                    var tSec = simNow / 1000;
                    window.VIEW = "hud";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = simNow;
                    window.WATCH = {};
                    for (var wi = 0; wi < cfg.watchKeys.length; wi++) {
                        window.WATCH[cfg.watchKeys[wi]] = 1;
                    }
                    window.HUD_HOVER = cfg.hoverKey || null;
                    window.HUD_PINNED_LOCK = null;
                    window.HISTS = {};
                    window.M = {
                        ts: tSec,
                        state: { lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: cfg.wifi.map(function(w) {
                            return {
                                bssid: w.bssid,
                                ssid: w.ssid,
                                mhz: w.mhz,
                                chan: w.chan || 6,
                                rssi: w.rssi,
                                first: tSec - 60,
                                last: tSec
                            };
                        }),
                        cells: []
                    };
                    window.render();
                    window.hudScopeLoop();

                    ctx.beginPath = function() { curPath = []; curArc = null; curClosed = false; return orig.beginPath.apply(this, arguments); };
                    ctx.moveTo = function(x, y) { curPath.push([x, y]); return orig.moveTo.apply(this, arguments); };
                    ctx.lineTo = function(x, y) { curPath.push([x, y]); return orig.lineTo.apply(this, arguments); };
                    ctx.arc = function(x, y, r) { curArc = { x: x, y: y, r: r }; return orig.arc.apply(this, arguments); };
                    ctx.closePath = function() { curClosed = true; return orig.closePath.apply(this, arguments); };
                    ctx.setLineDash = function(d) { curDash = Array.prototype.slice.call(d || []); return orig.setLineDash.apply(this, arguments); };
                    ctx.stroke = function() {
                        seq++;
                        var st = String(this.strokeStyle).toLowerCase();
                        if ((st === "#e21b79" || st === "#2dccd3" || st === "rgba(45, 204, 211, 0.82)") && !curClosed && !curArc && curPath.length >= 2) {
                            if (curPath[0][1] < window.HUD_SCOPE_PLOT.SH) {
                                stems.push({ seq: seq, style: st, dash: curDash.slice(), pts: curPath.slice() });
                            }
                        } else if (st === "#2dccd3" && curArc && Math.abs(curArc.r - 9) < 0.01) {
                            rings.push({ seq: seq, x: curArc.x, y: curArc.y, r: curArc.r });
                        }
                        return orig.stroke.apply(this, arguments);
                    };
                    ctx.fill = function() {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if (fl === "#e21b79" && curClosed && curPath.length === 4) {
                            diamonds.push({ seq: seq, cx: (curPath[1][0] + curPath[3][0]) / 2, cy: (curPath[0][1] + curPath[2][1]) / 2 });
                        }
                        return orig.fill.apply(this, arguments);
                    };
                    ctx.fillRect = function(x, y, w, h) {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if ((fl === "#e21b79" || fl === "#0b1628" || fl === "#0a101d") && w >= 48 && w <= 160 && h === 28) {
                            boxes.push({ seq: seq, fill: fl, x: x, y: y, w: w, h: h });
                        }
                        return orig.fillRect.apply(this, arguments);
                    };
                    ctx.strokeRect = function(x, y, w, h) {
                        seq++;
                        var st = String(this.strokeStyle).toLowerCase();
                        if (w >= 46 && w <= 166 && h >= 24 && h <= 35) {
                            borders.push({ seq: seq, stroke: st, x: x, y: y, w: w, h: h, lw: this.lineWidth });
                        }
                        return orig.strokeRect.apply(this, arguments);
                    };
                    ctx.fillText = function(txt, x, y) {
                        seq++;
                        texts.push({ seq: seq, text: String(txt), x: x, y: y, fill: String(this.fillStyle).toLowerCase() });
                        return orig.fillText.apply(this, arguments);
                    };

                    window.hudScopeLoop();
                    return {
                        plot: window.HUD_SCOPE_PLOT,
                        stems: stems,
                        diamonds: diamonds,
                        boxes: boxes,
                        borders: borders,
                        texts: texts,
                        rings: rings
                    };
                } finally {
                    for (var k in orig) ctx[k] = orig[k];
                    Date.now = origDateNow;
                    performance.now = origPerfNow;
                }
            }""",
            {"wifi": wifi_list, "watchKeys": watch_keys, "hoverKey": hover_key, "simNow": sim_now},
        )

    def test_case_a_adjacent_watched_emitters_single_row_zero_overlap(self):
        ctx, page, errors = self._open_hud()
        try:
            wifi = [
                {"bssid": "aa:00:00:00:00:01", "ssid": "WATCH_5G_A", "mhz": 5180, "chan": 36, "rssi": -38},
                {"bssid": "aa:00:00:00:00:02", "ssid": "WATCH_5G_B", "mhz": 5200, "chan": 40, "rssi": -41},
                {"bssid": "aa:00:00:00:00:03", "ssid": "WATCH_5G_C", "mhz": 5220, "chan": 44, "rssi": -44},
                {"bssid": "aa:00:00:00:00:04", "ssid": "WATCH_24_A", "mhz": 2412, "chan": 1, "rssi": -36},
                {"bssid": "aa:00:00:00:00:05", "ssid": "WATCH_24_B", "mhz": 2417, "chan": 2, "rssi": -42},
                {"bssid": "aa:00:00:00:00:06", "ssid": "OFFICE-MAIN", "mhz": 2462, "chan": 11, "rssi": -50},
            ]
            watch = [f"w:aa:00:00:00:00:0{i}" for i in range(1, 6)]
            res = self._trace_scope(page, wifi, watch)
            self.assertEqual(errors, [])

            boxes = res["boxes"]
            self.assertEqual(len(boxes), 6)
            for b in boxes:
                self.assertEqual(b["y"], 30, f"Callout box must sit on ty=30, got {b}")
                self.assertLessEqual(b["y"] + b["h"], 58, f"Callout box must not extend below y=58: {b}")

            watched_boxes = [b for b in boxes if b["fill"] == "#e21b79"]
            self.assertEqual(len(watched_boxes), 5)
            for wb in watched_boxes:
                self.assertEqual(wb["w"], 128, f"Expected compact 128px [LOCK] badge, got {wb}")

            # Zero horizontal overlap across all boxes (minimum 6px gap)
            sorted_boxes = sorted(boxes, key=lambda b: b["x"])
            for idx in range(1, len(sorted_boxes)):
                prev_r = sorted_boxes[idx - 1]["x"] + sorted_boxes[idx - 1]["w"]
                cur_l = sorted_boxes[idx]["x"]
                self.assertGreaterEqual(
                    cur_l - prev_r,
                    6,
                    f"Horizontal overlap or insufficient gap between {sorted_boxes[idx - 1]} and {sorted_boxes[idx]}",
                )

            # Elbowed dashed magenta leaders connect nudged watched boxes via y=60
            dashed_magenta = [s for s in res["stems"] if s["style"] == "#e21b79" and len(s["dash"]) > 0]
            self.assertEqual(len(dashed_magenta), 5)
            elbowed = [s for s in dashed_magenta if len(s["pts"]) == 4]
            self.assertGreaterEqual(len(elbowed), 2, "Expected nudged adjacent watched locks to use 4-point elbowed leaders")
            for s in elbowed:
                self.assertEqual(s["pts"][1][1], 60)
                self.assertEqual(s["pts"][2][1], 60)
                self.assertEqual(s["pts"][3][1], 58)
        finally:
            ctx.close()

    def test_case_b_eighth_ranked_weak_watched_target_visible_with_compact_lock(self):
        ctx, page, errors = self._open_hud()
        try:
            wifi = [
                {"bssid": "bb:00:00:00:00:01", "ssid": "STRONG_1", "mhz": 2412, "chan": 1, "rssi": -30},
                {"bssid": "bb:00:00:00:00:02", "ssid": "STRONG_2", "mhz": 2422, "chan": 3, "rssi": -34},
                {"bssid": "bb:00:00:00:00:03", "ssid": "STRONG_3", "mhz": 2437, "chan": 6, "rssi": -38},
                {"bssid": "bb:00:00:00:00:04", "ssid": "STRONG_4", "mhz": 2452, "chan": 9, "rssi": -42},
                {"bssid": "bb:00:00:00:00:05", "ssid": "STRONG_5", "mhz": 2462, "chan": 11, "rssi": -46},
                {"bssid": "bb:00:00:00:00:06", "ssid": "STRONG_6", "mhz": 5180, "chan": 36, "rssi": -50},
                {"bssid": "bb:00:00:00:00:07", "ssid": "STRONG_7", "mhz": 5240, "chan": 48, "rssi": -54},
                {"bssid": "bb:00:00:00:00:08", "ssid": "WEAK_TGT", "mhz": 5745, "chan": 149, "rssi": -72},
            ]
            res = self._trace_scope(page, wifi, ["w:bb:00:00:00:00:08"])
            self.assertEqual(errors, [])

            watched_boxes = [b for b in res["boxes"] if b["fill"] == "#e21b79"]
            self.assertEqual(len(watched_boxes), 1)
            self.assertEqual(watched_boxes[0]["w"], 128)
            self.assertEqual(watched_boxes[0]["y"], 30)

            lock_texts = [t["text"] for t in res["texts"] if t["text"].startswith("[LOCK] ")]
            self.assertEqual(lock_texts, ["[LOCK] WEAK_TGT"])

            # Dashed magenta leader present
            dashed_magenta = [s for s in res["stems"] if s["style"] == "#e21b79" and len(s["dash"]) > 0]
            self.assertEqual(len(dashed_magenta), 1)
        finally:
            ctx.close()

    def test_case_c_hover_unwatched_distinct_cyan_style_and_zero_wf_magenta(self):
        ctx, page, errors = self._open_hud()
        try:
            wifi = [
                {"bssid": "cc:00:00:00:00:01", "ssid": "WATCHED_AP", "mhz": 2412, "chan": 1, "rssi": -42},
                {"bssid": "cc:00:00:00:00:02", "ssid": "OFFICE-MAIN", "mhz": 5180, "chan": 36, "rssi": -48},
            ]
            # First run trace with hover on unwatched OFFICE-MAIN
            res = self._trace_scope(
                page,
                wifi,
                ["w:cc:00:00:00:00:01"],
                hover_key="w:cc:00:00:00:00:02",
            )
            self.assertEqual(errors, [])

            # Only 1 magenta [LOCK] box (for WATCHED_AP) and 1 dark-navy hover box (#0b1628) for OFFICE-MAIN
            watched_boxes = [b for b in res["boxes"] if b["fill"] == "#e21b79"]
            hover_boxes = [b for b in res["boxes"] if b["fill"] == "#0b1628"]
            self.assertEqual(len(watched_boxes), 1)
            self.assertEqual(len(hover_boxes), 1)

            # Hover box has cyan border (#2dccd3) and white text without [LOCK]
            hover_borders = [
                b for b in res["borders"]
                if b["stroke"] == "#2dccd3" and abs(b["x"] - (hover_boxes[0]["x"] + 0.5)) < 1.0
            ]
            self.assertEqual(len(hover_borders), 1)

            office_texts = [t for t in res["texts"] if "OFFICE-MAIN" in t["text"]]
            self.assertEqual(len(office_texts), 1)
            self.assertEqual(office_texts[0]["text"], "OFFICE-MAIN")
            self.assertEqual(office_texts[0]["fill"], "#ffffff")
            self.assertFalse(office_texts[0]["text"].startswith("[LOCK]"))

            # Painter order: hovered unwatched box painted before watched [LOCK] box
            self.assertLess(hover_boxes[0]["seq"], watched_boxes[0]["seq"])

            # Only 1 magenta diamond (watched target only), NOT on hovered unwatched peak
            self.assertEqual(len(res["diamonds"]), 1)

            # Solid cyan leader for hovered unwatched peak (no dash)
            hover_stems = [s for s in res["stems"] if s["style"] == "#2dccd3" and len(s["dash"]) == 0]
            self.assertEqual(len(hover_stems), 1)

            # Verify zero magenta pixels added to HUD_WF at hovered unwatched peak column
            wf_check = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1766000000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        window.hudWfClear();
                        window.HUD_HOVER = "w:cc:00:00:00:00:02";
                        var wfLogH = window.HUD_WF._logH || window.HUD_WF.height;
                        var stepMs = Math.ceil(10000 / wfLogH);
                        for (var k = 0; k < 4; k++) {
                            simNow += stepMs;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var target = null;
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (window.HUD_PEAKS[i].c.skey === "w:cc:00:00:00:00:02") {
                                target = window.HUD_PEAKS[i];
                                break;
                            }
                        }
                        var dpr = window.HUD_WF._dpr || 1;
                        var wctx = window.HUD_WF.getContext("2d");
                        var px = Math.max(0, Math.round((target.x - 10) * dpr));
                        var pw = Math.max(1, Math.round(20 * dpr));
                        var ph = Math.max(1, Math.round(6 * dpr));
                        var data = wctx.getImageData(px, 0, pw, ph).data;
                        var magPx = 0;
                        for (var j = 0; j < data.length; j += 4) {
                            if (data[j] > 120 && data[j + 1] < 60 && data[j + 2] > 60) magPx++;
                        }
                        return { magPx: magPx };
                    } finally {
                        Date.now = origDateNow;
                        performance.now = origPerfNow;
                    }
                }"""
            )
            self.assertEqual(wf_check["magPx"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
