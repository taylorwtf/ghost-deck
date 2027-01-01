"""Regression tests for HUD scope math, waterfall draw priority, and updateHudScope sync."""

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


class TestHudScopeAccuracyStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.build_peaks_body = _extract_function_body(
            cls.html, "function hudBuildPeaks(cons,curBuf)"
        )
        cls.update_body = _extract_function_body(
            cls.html, "function updateHudScope(cons)"
        )
        cls.hud_loop_body = _extract_function_body(cls.html, "function hudScopeLoop()")

    def test_dead_scope_x_removed_and_shared_helpers_present(self):
        self.assertNotIn("function scopeX(", self.html)
        self.assertIn(
            "function hudMapBin(mhz,radio){return SPEC_PROJ.mapBin(mhz,radio);}",
            self.html,
        )
        self.assertIn(
            "function hudBinToMhz(bin){return SPEC_PROJ.binToMhz(bin);}",
            self.html,
        )

    def test_update_hud_scope_syncs_peaks_and_zeros_empty_history(self):
        self.assertIn("hudBuildPeaks(HUD_CONS,null)", self.update_body)
        self.assertIn("pruneHudHover", self.update_body)
        self.assertIn("HUD_PK", self.update_body)
        self.assertIn("HUD_R", self.update_body)
        self.assertIn("hudBuildPeaks(HUD_CONS,HUD_CUR)", self.hud_loop_body)

    def test_es5_chrome56_compliance(self):
        forbidden = [
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\.\.\.", "spread/rest"),
        ]
        for name, body in (
            ("hudBuildPeaks", self.build_peaks_body),
            ("updateHudScope", self.update_body),
        ):
            for pat, label in forbidden:
                self.assertIsNone(
                    re.search(pat, body),
                    f"ES5 violation ({label}) found in {name}",
                )

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            src = (
                "function hudBuildPeaks(cons,curBuf)"
                + self.build_peaks_body
                + "\nfunction updateHudScope(cons)"
                + self.update_body
            )
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=src,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed:\n{proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeAccuracyBrowser(unittest.TestCase):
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

    def _open_hud_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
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

    def test_round_trip_bin_frequency_and_lte_band7_placement(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var samples = [
                        { label: "LTE B12 739", mhz: 739, radio: "LTE CELL", band: "A", maxErr: 40 },
                        { label: "LTE B2 1960", mhz: 1960, radio: "LTE CELL", band: "A", maxErr: 40 },
                        { label: "LTE B7 low 2620", mhz: 2620, radio: "LTE CELL", band: "A", maxErr: 40 },
                        { label: "LTE B7 mid 2655", mhz: 2655, radio: "LTE CELL", band: "A", maxErr: 40 },
                        { label: "LTE B7 high 2690", mhz: 2690, radio: "LTE CELL", band: "A", maxErr: 40 },
                        { label: "ISM Ch1 2412", mhz: 2412, radio: "WIFI", band: "B", maxErr: 3 },
                        { label: "ISM Ch6 2437", mhz: 2437, radio: "WIFI", band: "B", maxErr: 3 },
                        { label: "ISM Ch11 2462", mhz: 2462, radio: "WIFI", band: "B", maxErr: 3 },
                        { label: "UNII Ch36 5180", mhz: 5180, radio: "WIFI", band: "C", maxErr: 10 },
                        { label: "UNII Ch149 5745", mhz: 5745, radio: "WIFI", band: "C", maxErr: 10 },
                        { label: "UNII Ch165 5825", mhz: 5825, radio: "WIFI", band: "C", maxErr: 10 }
                    ];
                    var out = [];
                    for (var i = 0; i < samples.length; i++) {
                        var s = samples[i];
                        var bn = window.hudMapBin(s.mhz, s.radio);
                        var back = window.hudBinToMhz(bn);
                        var bnd = window.SPEC_PROJ.bandForBin(bn);
                        out.push({
                            label: s.label,
                            expectedBand: s.band,
                            actualBand: bnd.id,
                            bin: bn,
                            back: back,
                            err: Math.abs(back - s.mhz),
                            maxErr: s.maxErr
                        });
                    }
                    var edgeBins = [-50, 0, 1, 29, 30, 69, 70, 119, 999, NaN];
                    var edgeMhz = edgeBins.map(function(b) { return window.hudBinToMhz(b); });
                    var edgeMap = [
                        window.hudMapBin(-100, "LTE"),
                        window.hudMapBin(NaN, "WIFI"),
                        window.hudMapBin(99999, "WIFI")
                    ];
                    return { samples: out, edgeMhz: edgeMhz, edgeMap: edgeMap };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            for row in res["samples"]:
                self.assertEqual(
                    row["actualBand"],
                    row["expectedBand"],
                    f"{row['label']} mapped to band {row['actualBand']} (bin {row['bin']})",
                )
                self.assertLessEqual(
                    row["err"],
                    row["maxErr"],
                    f"{row['label']} round-trip error {row['err']:.2f} MHz > {row['maxErr']}",
                )
            for mhz in res["edgeMhz"]:
                self.assertIsNotNone(mhz)
                self.assertGreaterEqual(mhz, 700)
                self.assertLessEqual(mhz, 5885)
            for bn in res["edgeMap"]:
                self.assertGreaterEqual(bn, 0)
                self.assertLess(bn, 120)
        finally:
            ctx.close()

    def test_waterfall_draw_priority_strong_and_watched_emitters(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRaf = window.requestAnimationFrame;
                    var simNow = 1766500000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    window.requestAnimationFrame = function() { return 0; };
                    window.HUD_RAF = 0;
                    try {
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.SCENE = "ops";
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        // Prime HUD_WF canvas with current simulated monotonic clock
                        window.HUD_WF = null;
                        window.HUD_ABSENT_TS = 0;
                        window.HUD_ABSENT_HIDDEN = false;
                        window.hudScopeLoop();

                        // Case 1: co-channel strong (-28 dBm) vs weak (-82 dBm) unwatched cyan emitters
                        var cyanPair = [
                            { skey: "w:strong", id: "STRONG_AP", type: "WIFI", mhz: 2437, sig: -28 },
                            { skey: "w:weak", id: "WEAK_AP", type: "WIFI", mhz: 2437, sig: -82 }
                        ];
                        window.hudWfClear();
                        window.updateHudScope(cyanPair);
                        simNow += 350;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();

                        var dpr = window.HUD_WF._dpr || 1;
                        var peakX = Math.round(window.HUD_PEAKS[0].x * dpr);
                        var wctx = window.HUD_WF.getContext("2d");
                        var pxStrong = Array.prototype.slice.call(wctx.getImageData(peakX, 0, 1, 1).data);

                        // Compare against weak-only emitter on same bin
                        window.hudWfClear();
                        window.updateHudScope([cyanPair[1]]);
                        simNow += 350;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();
                        var pxWeakOnly = Array.prototype.slice.call(wctx.getImageData(peakX, 0, 1, 1).data);

                        // Case 2: watched weaker emitter (-74 dBm) overlapping stronger unwatched (-28 dBm)
                        window.WATCH = { "w:watched": 1 };
                        var mixedPair = [
                            { skey: "w:strong", id: "STRONG_AP", type: "WIFI", mhz: 2437, sig: -28 },
                            { skey: "w:watched", id: "WATCHED_AP", type: "WIFI", mhz: 2437, sig: -74 }
                        ];
                        window.hudWfClear();
                        window.updateHudScope(mixedPair);
                        simNow += 350;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();

                        // Sample across the watched bar width to detect magenta rails
                        var span = wctx.getImageData(Math.max(0, peakX - 10), 0, 21, 1).data;
                        var magentaPx = 0;
                        for (var i = 0; i < span.length; i += 4) {
                            if (span[i] > 60 && span[i] > span[i + 1] * 2) magentaPx++;
                        }

                        return {
                            pxStrong: pxStrong,
                            pxWeakOnly: pxWeakOnly,
                            magentaPx: magentaPx
                        };
                    } finally {
                        window.requestAnimationFrame = origRaf;
                        Date.now = origDateNow;
                        performance.now = origPerfNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            # Strong cyan green/blue channel must dominate over weak-only brightness
            self.assertGreater(
                res["pxStrong"][1],
                res["pxWeakOnly"][1] + 40,
                f"Weak emitter overwrote strong emitter in waterfall: strong={res['pxStrong']} weak={res['pxWeakOnly']}",
            )
            # Watched magenta rails must paint on top of stronger overlapping cyan bar
            self.assertGreater(
                res["magentaPx"],
                0,
                "Watched emitter was overwritten by stronger cyan emitter in waterfall",
            )
        finally:
            ctx.close()

    def test_update_hud_scope_immediate_sync_on_removal_invalid_and_empty(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origRaf = window.requestAnimationFrame;
                    // Suppress rAF so hudScopeLoop does NOT run after updateHudScope
                    window.requestAnimationFrame = function() { return 0; };
                    window.HUD_RAF = 0;
                    try {
                        // Inject two contact rows into #cb so we can verify .hi class sync
                        var cb = document.getElementById("cb");
                        cb.innerHTML =
                            '<div class="row hi" data-k="w:alpha">ALPHA</div>' +
                            '<div class="row" data-k="w:beta">BETA</div>';

                        var initial = [
                            { skey: "w:beta", id: "BETA", type: "WIFI", mhz: 5180, sig: -62 },
                            { skey: "w:alpha", id: "ALPHA", type: "WIFI", mhz: 2437, sig: -42 },
                            { skey: "w:nullsig", id: "BAD_SIG", type: "WIFI", mhz: 2412, sig: null },
                            { skey: "w:nomhz", id: "BAD_MHZ", type: "WIFI", mhz: null, sig: -50 }
                        ];
                        window.HUD_HOVER = "w:alpha";
                        window.updateHudScope(initial);

                        var peaksAfterInit = window.HUD_PEAKS.map(function(p) {
                            return { skey: p.c.skey, sig: p.sig, hovered: p.hovered };
                        });

                        // Remove hovered contact w:alpha without running hudScopeLoop
                        window.updateHudScope([initial[0]]);
                        var hoverAfterRemoval = window.HUD_HOVER;
                        var hiCountAfterRemoval = document.querySelectorAll("#cb .row.hi").length;
                        var peaksAfterRemoval = window.HUD_PEAKS.map(function(p) { return p.c.skey; });

                        // Seed non-zero HUD_PK and HUD_R, hover remaining contact, then clear HUD_CONS
                        for (var b = 0; b < window.HUD_PK.length; b++) window.HUD_PK[b] = 55;
                        for (var r = 0; r < window.HUD_R.length; r++) {
                            for (var c = 0; c < window.HUD_R[r].length; c++) window.HUD_R[r][c] = 33;
                        }
                        window.HUD_HOVER = "w:beta";
                        cb.querySelector('[data-k="w:beta"]').classList.add("hi");

                        window.updateHudScope([]);

                        var maxPkAfterEmpty = 0;
                        for (var b2 = 0; b2 < window.HUD_PK.length; b2++) {
                            if (window.HUD_PK[b2] > maxPkAfterEmpty) maxPkAfterEmpty = window.HUD_PK[b2];
                        }
                        var maxRAfterEmpty = 0;
                        for (var r2 = 0; r2 < window.HUD_R.length; r2++) {
                            for (var c2 = 0; c2 < window.HUD_R[r2].length; c2++) {
                                if (window.HUD_R[r2][c2] > maxRAfterEmpty) maxRAfterEmpty = window.HUD_R[r2][c2];
                            }
                        }

                        return {
                            peaksAfterInit: peaksAfterInit,
                            hoverAfterRemoval: hoverAfterRemoval,
                            hiCountAfterRemoval: hiCountAfterRemoval,
                            peaksAfterRemoval: peaksAfterRemoval,
                            peaksAfterEmptyLen: window.HUD_PEAKS.length,
                            hoverAfterEmpty: window.HUD_HOVER,
                            hiCountAfterEmpty: document.querySelectorAll("#cb .row.hi").length,
                            maxPkAfterEmpty: maxPkAfterEmpty,
                            maxRAfterEmpty: maxRAfterEmpty
                        };
                    } finally {
                        window.requestAnimationFrame = origRaf;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            # Invalid contacts filtered out, valid contacts sorted descending by sig
            self.assertEqual(
                res["peaksAfterInit"],
                [
                    {"skey": "w:alpha", "sig": -42, "hovered": True},
                    {"skey": "w:beta", "sig": -62, "hovered": False},
                ],
            )
            # Removing hovered contact immediately clears HUD_HOVER, .hi class, and HUD_PEAKS
            self.assertIsNone(res["hoverAfterRemoval"])
            self.assertEqual(res["hiCountAfterRemoval"], 0)
            self.assertEqual(res["peaksAfterRemoval"], ["w:beta"])
            # Empty contact set immediately clears HUD_PEAKS, HUD_HOVER, .hi, HUD_PK, and HUD_R
            self.assertEqual(res["peaksAfterEmptyLen"], 0)
            self.assertIsNone(res["hoverAfterEmpty"])
            self.assertEqual(res["hiCountAfterEmpty"], 0)
            self.assertEqual(res["maxPkAfterEmpty"], 0)
            self.assertEqual(res["maxRAfterEmpty"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
