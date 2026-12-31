"""Regression tests for splitting HUD_GRID_OVL above 2.5D terrain in #hudScopeC."""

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


class TestHudScopeGridOverlayStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_grid_overlay_declared_and_strict_es5(self):
        self.assertIn("HUD_GRID_OVL=null", self.html)
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        self.assertIn("HUD_GRID_OVL", hud_body)
        self.assertIn("hudGridOvl", hud_body)
        self.assertIn("x.drawImage(hudGridOvl,0,0,hudGridOvl.width,hudGridOvl.height,0,0,W,SH);", hud_body)

        # Strict Chrome 56 ES5 checks on hudScopeLoop
        self.assertNotRegex(hud_body, r"\b(?:let|const)\s+", "ES6 declaration in hudScopeLoop")
        self.assertNotIn("=>", hud_body, "Arrow function in hudScopeLoop")
        self.assertNotIn("`", hud_body, "Template literal in hudScopeLoop")
        self.assertNotIn("?.", hud_body, "Optional chaining in hudScopeLoop")

        acorn = shutil.which("acorn")
        if acorn:
            src = "function hudScopeLoop()" + hud_body
            proc = subprocess.run(
                [acorn, "--ecma5", "--silent"],
                input=src,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed: {proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeGridOverlayBrowser(unittest.TestCase):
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

    def _open_hud(self, width, height, disable_path2d=False, night=False, with_emitters=False):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        if disable_path2d:
            page.add_init_script("window.Path2D = undefined;")
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.locator("#enterB").click()
        page.wait_for_timeout(350)
        if night:
            page.evaluate("document.body.classList.add('night');")
        if with_emitters:
            page.evaluate(
                """() => {
                    window.HUD_CONS = [
                        {skey:'l:lte1', id:'LTE-B2', type:'LTE CELL', mhz:1950, sig:-42, freq:'B2 1950'},
                        {skey:'w:ap1', id:'CORP-2G', type:'WIFI BSS', mhz:2437, sig:-38, freq:'2437'},
                        {skey:'w:ap2', id:'LAB-5G', type:'WIFI BSS', mhz:5500, sig:-48, freq:'5500'}
                    ];
                }"""
            )
        else:
            page.evaluate("window.HUD_CONS = [];")
        # Force deterministic terrain + grid frames
        page.evaluate(
            """() => {
                window.HUD_BG_DIRTY = true;
                window.HUD_TERRAIN_DIRTY = true;
                window.HUD_LAST_TS = 0;
                window.HUD_RIDGE_ACC = 0;
                for (var i = 0; i < 10; i++) {
                    window.HUD_RIDGE_ACC = window.HUD_RIDGE_STEP_MS;
                    window.hudScopeLoop();
                }
            }"""
        )
        return ctx, page, errors

    def _audit_grid_survival(self, page):
        return page.evaluate(
            """() => {
                var c = document.getElementById('hudScopeC');
                var ovl = window.HUD_GRID_OVL;
                var plot = window.HUD_SCOPE_PLOT;
                var dpr = (typeof c._dpr === 'number' && c._dpr > 0) ? c._dpr : 1;
                var W = plot.W, SH = plot.SH, pL = plot.pL, pR = plot.pR, pW = pR - pL;
                var pIn = plot.pIn, baseNear = plot.baseNear, baseFar = plot.baseFar, peakH = plot.peakH;
                var invHudBins = 1 / (window.HUD_BINS - 1);
                var bd1 = pL + (30 * invHudBins) * pW;
                var bd2 = pL + (70 * invHudBins) * pW;
                var clipBot = Math.min(SH - 12, baseNear + 2);

                var cx = c.getContext('2d');
                var gx = ovl.getContext('2d');
                var cw = c.width, ch = Math.round(SH * dpr);
                var scopeData = cx.getImageData(0, 0, cw, ch).data;
                var ovlData = gx.getImageData(0, 0, ovl.width, ovl.height).data;

                function isNonBlack(data, w, px, py) {
                    var ix = Math.max(0, Math.min(w - 1, Math.round(px * dpr)));
                    var iy = Math.max(0, Math.min(ch - 1, Math.round(py * dpr)));
                    var idx = (iy * w + ix) * 4;
                    return (data[idx] + data[idx + 1] + data[idx + 2]) > 0;
                }
                function ovlAlpha(px, py) {
                    var ix = Math.max(0, Math.min(ovl.width - 1, Math.round(px * dpr)));
                    var iy = Math.max(0, Math.min(ovl.height - 1, Math.round(py * dpr)));
                    return ovlData[(iy * ovl.width + ix) * 4 + 3];
                }

                // 1. Five horizontal dBm gridlines across interior span [pL + pIn, pR - pIn]
                var dbLevels = [
                    ['-10', baseNear - peakH],
                    ['-35', baseNear - peakH * 0.75],
                    ['-60', baseNear - peakH * 0.50],
                    ['-85', baseNear - peakH * 0.25],
                    ['-110', baseNear]
                ];
                var xStart = Math.ceil(pL + pIn);
                var xEnd = Math.floor(pR - pIn);
                var dbResults = {};
                for (var di = 0; di < dbLevels.length; di++) {
                    var lbl = dbLevels[di][0], dy = dbLevels[di][1];
                    var total = 0, surviving = 0;
                    for (var x0 = xStart; x0 <= xEnd; x0 += 2) {
                        if (ovlAlpha(x0, dy + 0.5) > 0) {
                            total++;
                            if (isNonBlack(scopeData, cw, x0, dy + 0.5)) surviving++;
                        }
                    }
                    dbResults[lbl] = {total: total, surviving: surviving};
                }

                // 2. Two vertical band dividers (bd1, bd2) across interior plot height [30, clipBot - 2]
                var divResults = {};
                var divs = [['bd1', bd1], ['bd2', bd2]];
                for (var vi = 0; vi < divs.length; vi++) {
                    var dName = divs[vi][0], dx = divs[vi][1];
                    var vTotal = 0, vSurv = 0;
                    for (var y0 = 30; y0 <= clipBot - 2; y0 += 2) {
                        if (ovlAlpha(dx + 0.5, y0) > 0) {
                            vTotal++;
                            if (isNonBlack(scopeData, cw, dx + 0.5, y0)) vSurv++;
                        }
                    }
                    divResults[dName] = {total: vTotal, surviving: vSurv};
                }

                // 3. Both interior 2.5D perspective rails (rail1 at bin 30, rail2 at bin 70)
                var railDefs = [
                    ['rail1', bd1, pL + pIn + (30 * invHudBins) * (pW - pIn * 2)],
                    ['rail2', bd2, pL + pIn + (70 * invHudBins) * (pW - pIn * 2)]
                ];
                var railResults = {};
                for (var ri = 0; ri < railDefs.length; ri++) {
                    var rName = railDefs[ri][0], rx0 = railDefs[ri][1], rx1 = railDefs[ri][2];
                    var rTotal = 0, rSurv = 0;
                    for (var s = 1; s <= 21; s++) {
                        var t = s / 22;
                        var px = rx0 + (rx1 - rx0) * t;
                        var py = baseNear + (baseFar - baseNear) * t;
                        if (py < 29 || py > clipBot - 1) continue;
                        var hitOvl = false, hitScope = false;
                        for (var oy = -1; oy <= 1; oy++) {
                            for (var ox = -1; ox <= 1; ox++) {
                                if (ovlAlpha(px + ox, py + oy) > 0) hitOvl = true;
                                if (isNonBlack(scopeData, cw, px + ox, py + oy)) hitScope = true;
                            }
                        }
                        if (hitOvl) {
                            rTotal++;
                            if (hitScope) rSurv++;
                        }
                    }
                    railResults[rName] = {total: rTotal, surviving: rSurv};
                }

                // 4. Verify HUD_GRID_OVL is transparent in empty area (e.g., left margin x=2, y=2)
                var emptyAlpha = ovlAlpha(2, 2);

                return {
                    plot: plot,
                    db: dbResults,
                    divs: divResults,
                    rails: railResults,
                    emptyAlpha: emptyAlpha,
                    nightClass: document.body.classList.contains('night')
                };
            }"""
        )

    def test_grid_dividers_and_rails_survive_across_viewports_and_night_mode(self):
        configs = [
            (1280, 800, False, False),
            (1280, 800, False, True),
            (800, 1280, False, False),
            (1920, 1080, False, False),
            (1280, 800, True, False),  # non-Path2D fallback
        ]
        for width, height, disable_path2d, night in configs:
            label = f"{width}x{height} path2d={not disable_path2d} night={night}"
            ctx, page, errors = self._open_hud(
                width, height, disable_path2d=disable_path2d, night=night
            )
            try:
                self.assertEqual(errors, [], f"Page errors ({label}): {errors}")
                audit = self._audit_grid_survival(page)
                self.assertEqual(audit["emptyAlpha"], 0, f"HUD_GRID_OVL must be transparent ({label})")
                self.assertEqual(audit["nightClass"], night)

                for db_lbl in ("-10", "-35", "-60", "-85", "-110"):
                    res = audit["db"][db_lbl]
                    self.assertGreater(res["total"], 0, f"Missing {db_lbl} dBm reference on HUD_GRID_OVL ({label})")
                    self.assertEqual(
                        res["surviving"],
                        res["total"],
                        f"Erased {db_lbl} dBm gridline pixels ({label}): {res}",
                    )

                for div_name in ("bd1", "bd2"):
                    res = audit["divs"][div_name]
                    self.assertGreater(res["total"], 0, f"Missing {div_name} on HUD_GRID_OVL ({label})")
                    self.assertEqual(
                        res["surviving"],
                        res["total"],
                        f"Erased {div_name} divider pixels ({label}): {res}",
                    )

                for rail_name in ("rail1", "rail2"):
                    res = audit["rails"][rail_name]
                    self.assertGreater(res["total"], 0, f"Missing {rail_name} on HUD_GRID_OVL ({label})")
                    self.assertEqual(
                        res["surviving"],
                        res["total"],
                        f"Erased {rail_name} perspective rail pixels ({label}): {res}",
                    )
            finally:
                ctx.close()

    def test_layer_order_and_dirty_rebuild_idempotence(self):
        ctx, page, errors = self._open_hud(1280, 800, with_emitters=True)
        try:
            self.assertEqual(errors, [], f"Unexpected errors: {errors}")
            res = page.evaluate(
                """() => {
                    var events = [];
                    var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                    var origFill = CanvasRenderingContext2D.prototype.fill;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origStroke = CanvasRenderingContext2D.prototype.stroke;
                    try {
                        CanvasRenderingContext2D.prototype.drawImage = function(img) {
                            if (this.canvas && this.canvas.id === 'hudScopeC') {
                                if (img === window.HUD_BG) events.push('HUD_BG');
                                else if (img === window.HUD_GRID_OVL) events.push('HUD_GRID_OVL');
                                else if (img === window.HUD_WF) events.push('HUD_WF');
                            }
                            return origDrawImage.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fill = function() {
                            if (this.canvas && this.canvas.id === 'hudScopeC' && this.fillStyle === '#000000') {
                                events.push('TERRAIN_FILL');
                            }
                            return origFill.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fillRect = function() {
                            if (this.canvas && this.canvas.id === 'hudScopeC' && String(this.fillStyle).replace(/\\s+/g, '') === 'rgba(255,255,255,0.88)') {
                                events.push('PEAK_CAP');
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        window.hudScopeLoop();
                    } finally {
                        CanvasRenderingContext2D.prototype.drawImage = origDrawImage;
                        CanvasRenderingContext2D.prototype.fill = origFill;
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.stroke = origStroke;
                    }

                    // Check dirty rebuild without dimension change does not double-alpha HUD_GRID_OVL
                    var ovl = window.HUD_GRID_OVL;
                    var gx = ovl.getContext('2d');
                    var before = Array.prototype.slice.call(gx.getImageData(0, 0, ovl.width, ovl.height).data);
                    window.HUD_BG_DIRTY = true;
                    window.hudScopeLoop();
                    var after = Array.prototype.slice.call(gx.getImageData(0, 0, ovl.width, ovl.height).data);
                    var diffs = 0;
                    for (var i = 0; i < before.length; i++) {
                        if (before[i] !== after[i]) diffs++;
                    }
                    return {events: events, dirtyRebuildDiffs: diffs};
                }"""
            )
            ev = res["events"]
            self.assertIn("HUD_BG", ev)
            self.assertIn("HUD_GRID_OVL", ev)
            self.assertIn("PEAK_CAP", ev)

            bg_idx = ev.index("HUD_BG")
            ovl_idx = ev.index("HUD_GRID_OVL")
            fill_indices = [i for i, e in enumerate(ev) if e == "TERRAIN_FILL"]
            cap_indices = [i for i, e in enumerate(ev) if e == "PEAK_CAP"]

            self.assertEqual(len(fill_indices), 8, f"Expected 8 terrain fills: {ev}")
            self.assertLess(bg_idx, fill_indices[0], f"HUD_BG must precede terrain fills: {ev}")
            self.assertLess(fill_indices[-1], ovl_idx, f"HUD_GRID_OVL must follow all 8 terrain fills: {ev}")
            self.assertLess(ovl_idx, cap_indices[0], f"Peak caps must follow HUD_GRID_OVL: {ev}")
            self.assertEqual(
                res["dirtyRebuildDiffs"],
                0,
                "Dirty rebuild without resize must clear HUD_GRID_OVL cleanly (no alpha doubling)",
            )
        finally:
            ctx.close()

    def test_inter_slice_terrain_occlusion_preserved_path2d_and_fallback(self):
        """Foreground slice 0 opaque fill must occlude background slice 7 cyan ridge in both paths."""
        results = {}
        for disable_path2d in (False, True):
            ctx, page, errors = self._open_hud(1280, 800, disable_path2d=disable_path2d)
            try:
                self.assertEqual(errors, [], f"Unexpected errors: {errors}")
                res = page.evaluate(
                    """() => {
                        // Place a tall spike in back slice 7 and an even taller opaque wall in front slice 0
                        var plot = window.HUD_SCOPE_PLOT;
                        var pL = plot.pL, pR = plot.pR, pW = pR - pL;
                        var pIn = plot.pIn, baseNear = plot.baseNear, baseFar = plot.baseFar, peakH = plot.peakH;
                        var midBin = Math.floor(window.HUD_BINS / 2);

                        // Freeze HUD_CONS empty and inject deterministic slices directly
                        window.HUD_CONS = [];
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_LAST_TS = performance.now();
                        for (var s = 0; s < window.HUD_R.length; s++) {
                            for (var b = 0; b < window.HUD_BINS; b++) {
                                window.HUD_R[s][b] = 0;
                            }
                        }
                        // Slice 2 has a modest ridge below slice 0's tall foreground ridge covering the same x
                        for (var b2 = midBin - 8; b2 <= midBin + 8; b2++) {
                            window.HUD_R[2][b2] = 10;
                            window.HUD_R[0][b2] = 95;
                        }
                        window.HUD_TERRAIN_DIRTY = true;
                        // Avoid advancing ridge accumulator
                        var origNow = performance.now;
                        performance.now = function() { return window.HUD_LAST_TS; };
                        try {
                            window.hudScopeLoop();
                        } finally {
                            performance.now = origNow;
                        }

                        // Sample a pixel strictly inside front slice 0's black interior (between front ridge and baseNear),
                        // away from any horizontal dBm gridline or vertical divider, where slice 2's ridge would have been.
                        var c = document.getElementById('hudScopeC');
                        var cx = c.getContext('2d');
                        var dpr = (typeof c._dpr === 'number' && c._dpr > 0) ? c._dpr : 1;
                        var depth2 = 2 / Math.max(1, window.HUD_R.length - 1);
                        var inset2 = depth2 * pIn;
                        var sampleX = (pL + inset2) + (midBin / (window.HUD_BINS - 1)) * (pW - inset2 * 2);
                        var yBase2 = baseNear - depth2 * (baseNear - baseFar);
                        var backY = yBase2 - (10 * ((1 - depth2 * 0.50) * peakH) / 100);
                        var ovl = window.HUD_GRID_OVL;
                        var gx = ovl.getContext('2d');
                        var sampleY = Math.round(backY);
                        var ovlPx = gx.getImageData(Math.round(sampleX * dpr), Math.round(sampleY * dpr), 1, 1).data;
                        var scopePx = cx.getImageData(Math.round(sampleX * dpr), Math.round(sampleY * dpr), 1, 1).data;
                        return {
                            ovlAlpha: ovlPx[3],
                            scopeRgb: [scopePx[0], scopePx[1], scopePx[2]],
                            backY: backY,
                            frontRidgeY: baseNear - 0.95 * peakH
                        };
                    }"""
                )
                results[disable_path2d] = res
                self.assertGreater(res["backY"], res["frontRidgeY"] + 2)
                if res["ovlAlpha"] == 0:
                    # Strictly occluded by foreground slice 0's opaque #000000 fill (back slice 7 cyan ridge hidden)
                    self.assertEqual(res["scopeRgb"], [0, 0, 0], f"Back slice leaked through front slice: {res}")
            finally:
                ctx.close()
        self.assertEqual(results[False]["scopeRgb"], results[True]["scopeRgb"])


if __name__ == "__main__":
    unittest.main()
