"""Regression tests for boot morph occlusion interpolation and unified local-maxima peak caps."""

import functools
import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_boot_teardown_cleanup import _extract_boot_iife
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
    _make_field_payload,
)
from tests.test_terrain_and_boot_perf import _extract_function_body

NODE_BIN = shutil.which("node") or "/opt/nvm/versions/node/v22.23.5/bin/node"
if not os.path.exists(NODE_BIN):
    NODE_BIN = None

ACORN_BIN = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
if not os.path.exists(ACORN_BIN):
    ACORN_BIN = None


def _extract_function_full(src, func_sig):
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
                return src[start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


class TestBootMorphAndPeakCapsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.spec_proj_src = _extract_function_full(cls.html, "var SPEC_PROJ=(function()") + ")();"
        cls.hud_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")
        cls.tick_body = _extract_function_body(cls.html, "function tick()")
        cls.boot_iife = _extract_boot_iife(cls.html)

    def test_shared_helper_used_by_both_hud_and_boot(self):
        self.assertIn("function drawPeakHoldCaps(", self.spec_proj_src)
        self.assertIn("drawPeakHoldCaps:drawPeakHoldCaps", self.spec_proj_src)
        self.assertIn("SPEC_PROJ.drawPeakHoldCaps(x,HUD_PK,HUD_BINS,3.8,", self.hud_loop_src)
        self.assertIn("SPEC_PROJ.drawPeakHoldCaps(x,binPeak,BINS,14,", self.tick_body)

    def test_boot_tick_keeps_clip_rails_occlusion_and_restore_unconditional_during_morph(self):
        terrain_block_start = self.tick_body.index("if(t>=0.36){")
        terrain_block_end = self.tick_body.index(
            "// Front-ridge real emitter callout stems", terrain_block_start
        )
        terrain_block = self.tick_body[terrain_block_start:terrain_block_end]

        self.assertNotIn("if(!morphing)", terrain_block)
        self.assertIn("x.save();x.beginPath();x.rect(clipL,clipTop,", terrain_block)
        self.assertIn("x.clip();", terrain_block)
        self.assertIn("fillP.lineTo(mL+span,fillBot);fillP.lineTo(mL,fillBot);fillP.closePath();", terrain_block)
        self.assertIn("x.lineTo(mL+span,fillBot);x.lineTo(mL,fillBot);x.closePath();", terrain_block)
        self.assertIn("x.restore();", terrain_block)

    @unittest.skipIf(ACORN_BIN is None, "acorn is not installed")
    def test_spec_proj_hud_loop_and_boot_iife_parse_strict_es5(self):
        for label, code in (
            ("SPEC_PROJ", self.spec_proj_src),
            ("hudScopeLoop", self.hud_loop_src),
            ("bootIIFE", self.boot_iife),
        ):
            proc = subprocess.run(
                [ACORN_BIN, "--ecma5", "--silent"],
                input=code,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on {label}: {proc.stderr}",
            )


@unittest.skipIf(NODE_BIN is None, "node is not installed")
class TestDrawPeakHoldCapsNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        cls.spec_proj_src = _extract_function_full(html, "var SPEC_PROJ=(function()") + ")();"

    def test_gaussian_skirt_single_cap_scaling_floor_and_fade(self):
        driver = (
            self.spec_proj_src
            + r"""
function runDraw(peaks, floor, xLeft, width, baseNear, peakH, alpha) {
  var draws = [];
  var ctx = {
    fillStyle: "",
    fillRect: function(x, y, w, h) {
      draws.push({ x: x, y: y, w: w, h: h, fillStyle: this.fillStyle });
    }
  };
  SPEC_PROJ.drawPeakHoldCaps(ctx, peaks, peaks.length, floor, xLeft, width, baseNear, peakH, alpha);
  return draws;
}

// 11-bin Gaussian skirt matching deck/index.html boot emitter injection
var bins = 120;
var skirt = new Array(bins);
for (var i = 0; i < bins; i++) skirt[i] = 2.0;
var crest = 48;
for (var dk = -5; dk <= 5; dk++) {
  skirt[crest + dk] = Math.max(skirt[crest + dk], 65 * Math.exp(-(dk * dk) / 5.2));
}

var wideBoot = runDraw(skirt, 14, 72, 1784, 900, 360, 0.88);
var narrowBoot = runDraw(skirt, 14, 58, 280, 500, 200, 0.88);
var fadedBoot = runDraw(skirt, 14, 72, 1784, 900, 360, 0.44);
var zeroAlpha = runDraw(skirt, 14, 72, 1784, 900, 360, 0.0);

// Plateau + boundary bins
var edgePeaks = new Array(bins);
for (var j = 0; j < bins; j++) edgePeaks[j] = 0;
edgePeaks[0] = 30;
edgePeaks[50] = 55;
edgePeaks[51] = 55;
edgePeaks[52] = 55;
edgePeaks[bins - 1] = 25;
var edgeDraws = runDraw(edgePeaks, 14, 0, 1190, 400, 200, 0.88);

console.log(JSON.stringify({
  wideBoot: wideBoot,
  narrowBoot: narrowBoot,
  fadedBoot: fadedBoot,
  zeroAlpha: zeroAlpha,
  edgeDraws: edgeDraws
}));
"""
        )
        proc = subprocess.run(
            [NODE_BIN, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        res = json.loads(proc.stdout.strip())

        self.assertEqual(len(res["wideBoot"]), 1)
        cap = res["wideBoot"][0]
        self.assertEqual(cap["w"], 4)
        self.assertEqual(cap["h"], 2)
        self.assertEqual(cap["fillStyle"], "rgba(255,255,255,0.88)")
        expected_x = 72 + (48 / 119.0) * 1784 - 2.0
        self.assertAlmostEqual(cap["x"], expected_x, delta=0.01)

        self.assertEqual(len(res["narrowBoot"]), 1)
        self.assertEqual(res["narrowBoot"][0]["w"], 2)
        self.assertEqual(res["narrowBoot"][0]["h"], 2)

        self.assertEqual(len(res["fadedBoot"]), 1)
        self.assertEqual(res["fadedBoot"][0]["fillStyle"], "rgba(255,255,255,0.440)")

        self.assertEqual(len(res["zeroAlpha"]), 0)
        self.assertEqual(len(res["edgeDraws"]), 3)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestBootMorphAndPeakCapsBrowser(unittest.TestCase):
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

    def _open_boot_page(self, disable_path2d=False, wifi_rows=None, viewport=None):
        vp = viewport or {"width": 1440, "height": 900}
        ctx = self.browser.new_context(viewport=vp)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        if wifi_rows is None:
            _install_api_stubs(page)
        else:
            field_data = _make_field_payload()
            stage2_data = {
                "state": {
                    "wifi": "LIVE",
                    "lte": "STANDBY",
                    "ble": "STANDBY",
                    "gnss": "LIVE",
                    "rtl_sdr": "STANDBY",
                    "sdcard": "LIVE",
                    "wifi_networks": len(wifi_rows),
                    "lte_cells": [],
                },
                "watchdog": {},
                "wifi": wifi_rows,
                "ring": ["ring_001.bin"],
                "mib": None,
                "paging": None,
                "phy": None,
                "ha_ts": None,
                "cells_n": 0,
                "gnss_n": 1,
            }

            def handle_route(route):
                url = route.request.url
                if "/api/stage2" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(stage2_data),
                    )
                elif "/api/field" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(field_data),
                    )
                elif "/api/" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body="{}",
                    )
                else:
                    route.continue_()

            page.route("**/*", handle_route)

        if disable_path2d:
            page.add_init_script("window.Path2D = undefined;")

        page.add_init_script(
            """
            (function() {
                window.__bootTrace = {
                    frames: [],
                    cur: null
                };
                function newFrame() {
                    var bz = document.getElementById('bootz');
                    return {
                        morph: !!(bz && bz.className && bz.className.indexOf('morph') !== -1),
                        saves: 0,
                        restores: 0,
                        clips: [],
                        lastRect: null,
                        fills: [],
                        caps: [],
                        railStrokes: []
                    };
                }
                var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                CanvasRenderingContext2D.prototype.clearRect = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        if (window.__bootTrace.cur) {
                            window.__bootTrace.frames.push(window.__bootTrace.cur);
                        }
                        window.__bootTrace.cur = newFrame();
                    }
                    return origClearRect.apply(this, arguments);
                };
                var origSave = CanvasRenderingContext2D.prototype.save;
                CanvasRenderingContext2D.prototype.save = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && window.__bootTrace.cur) {
                        window.__bootTrace.cur.saves++;
                    }
                    return origSave.apply(this, arguments);
                };
                var origRestore = CanvasRenderingContext2D.prototype.restore;
                CanvasRenderingContext2D.prototype.restore = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && window.__bootTrace.cur) {
                        window.__bootTrace.cur.restores++;
                    }
                    return origRestore.apply(this, arguments);
                };
                var origRect = CanvasRenderingContext2D.prototype.rect;
                CanvasRenderingContext2D.prototype.rect = function(rx, ry, rw, rh) {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && window.__bootTrace.cur) {
                        window.__bootTrace.cur.lastRect = { x: rx, y: ry, w: rw, h: rh };
                    }
                    return origRect.apply(this, arguments);
                };
                var origClip = CanvasRenderingContext2D.prototype.clip;
                CanvasRenderingContext2D.prototype.clip = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && window.__bootTrace.cur) {
                        window.__bootTrace.cur.clips.push(window.__bootTrace.cur.lastRect);
                    }
                    return origClip.apply(this, arguments);
                };
                var origFill = CanvasRenderingContext2D.prototype.fill;
                CanvasRenderingContext2D.prototype.fill = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && window.__bootTrace.cur) {
                        window.__bootTrace.cur.fills.push(String(this.fillStyle));
                    }
                    return origFill.apply(this, arguments);
                };
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                    if (
                        this.canvas &&
                        this.canvas.id === 'bootCanvas' &&
                        window.__bootTrace.cur &&
                        rh === 2 &&
                        rw >= 2 &&
                        rw <= 4 &&
                        String(this.fillStyle).indexOf('255, 255, 255') !== -1
                    ) {
                        window.__bootTrace.cur.caps.push({
                            x: rx,
                            y: ry,
                            w: rw,
                            h: rh,
                            fillStyle: String(this.fillStyle)
                        });
                    }
                    return origFillRect.apply(this, arguments);
                };
                var origStroke = CanvasRenderingContext2D.prototype.stroke;
                CanvasRenderingContext2D.prototype.stroke = function() {
                    if (
                        this.canvas &&
                        this.canvas.id === 'bootCanvas' &&
                        window.__bootTrace.cur &&
                        this.lineWidth === 1 &&
                        String(this.strokeStyle).indexOf('45, 204, 211') !== -1
                    ) {
                        window.__bootTrace.cur.railStrokes.push(String(this.strokeStyle));
                    }
                    return origStroke.apply(this, arguments);
                };
            })();
            """
        )

        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        return ctx, page, errors

    def test_single_strong_emitter_draws_single_crest_cap_on_boot_canvas(self):
        wifi_rows = [
            {
                "bssid": "aa:bb:cc:dd:ee:11",
                "ssid": "SINGLE-CARRIER",
                "rssi": -24,
                "mhz": 2437,
                "last": int(time.time()),
            }
        ]
        ctx, page, errors = self._open_boot_page(wifi_rows=wifi_rows)
        try:
            # Wait past 1.48s acquisition sweep so the Gaussian skirt is fully settled
            page.wait_for_timeout(1850)
            res = page.evaluate(
                """() => {
                    var frames = window.__bootTrace.frames;
                    var last = frames.length ? frames[frames.length - 1] : window.__bootTrace.cur;
                    var g = window.__bootGeom;
                    var expectedBin = window.SPEC_PROJ.mapBin(2437, "wifi");
                    return {
                        caps: last ? last.caps : [],
                        expectedBin: expectedBin,
                        pL: g.pL,
                        pW: g.pR - g.pL
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(
                len(res["caps"]),
                1,
                f"Expected exactly 1 local-maxima cap for single Gaussian emitter, got {res['caps']}",
            )
            cap = res["caps"][0]
            drawn_bin = round(((cap["x"] + cap["w"] * 0.5 - res["pL"]) / res["pW"]) * 119)
            self.assertEqual(drawn_bin, res["expectedBin"])
        finally:
            ctx.close()

    def test_morph_preserves_clip_occlusion_fills_and_save_restore_balance(self):
        for disable_path2d in (False, True):
            mode = "fallback" if disable_path2d else "path2d"
            with self.subTest(mode=mode):
                ctx, page, errors = self._open_boot_page(disable_path2d=disable_path2d)
                try:
                    # Wait until boot spectrum is active and peaks have settled
                    page.wait_for_timeout(1800)
                    page.locator("#enterB").click()
                    page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

                    res = page.evaluate(
                        """() => {
                            var frames = window.__bootTrace.frames.slice();
                            if (window.__bootTrace.cur) frames.push(window.__bootTrace.cur);
                            var morphFrames = frames.filter(function(f) { return f.morph; });
                            return {
                                morphCount: morphFrames.length,
                                morphFrames: morphFrames,
                                geom: window.__bootGeom
                            };
                        }"""
                    )
                    self.assertEqual(errors, [], f"Unexpected page errors ({mode}): {errors}")
                    self.assertGreaterEqual(
                        res["morphCount"],
                        3,
                        f"Expected multiple morph frames in {mode} mode, got {res['morphCount']}",
                    )

                    morph_frames = res["morphFrames"]
                    for idx, fr in enumerate(morph_frames):
                        self.assertEqual(
                            fr["saves"],
                            fr["restores"],
                            f"Unbalanced save/restore on morph frame {idx} ({mode}): {fr}",
                        )
                        self.assertGreaterEqual(
                            len(fr["clips"]),
                            1,
                            f"Missing clip() on morph frame {idx} ({mode})",
                        )
                        self.assertEqual(
                            len(fr["fills"]),
                            8,
                            f"Expected 8 slice occlusion fills on morph frame {idx} ({mode}), got {len(fr['fills'])}",
                        )

                    # First morph frame should have solid #000000 occlusion, caps, and rails
                    first_m = morph_frames[0]
                    self.assertTrue(
                        any(f in ("#000000", "rgb(0, 0, 0)") for f in first_m["fills"]),
                        f"Expected solid black occlusion on early morph frame ({mode}): {first_m['fills']}",
                    )
                    self.assertGreaterEqual(
                        len(first_m["caps"]),
                        1,
                        f"Expected peak-hold caps visible on early morph frame ({mode})",
                    )
                    self.assertGreaterEqual(
                        len(first_m["railStrokes"]),
                        1,
                        f"Expected perspective rails stroked on early morph frame ({mode})",
                    )

                    # Clip rectangle should interpolate upward toward hudTop across the morph
                    first_clip = morph_frames[0]["clips"][0]
                    last_clip = morph_frames[-1]["clips"][0]
                    self.assertLess(
                        last_clip["y"],
                        first_clip["y"],
                        f"Expected clip top to interpolate upward during morph ({mode}): first={first_clip}, last={last_clip}",
                    )
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
