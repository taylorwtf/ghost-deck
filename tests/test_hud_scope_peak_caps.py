"""Regression tests for HUD scope peak-hold caps on local maxima with bin-clamped width."""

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


class TestHudScopePeakCapsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")

    def test_hud_scope_loop_is_strict_es5_and_parses_in_node(self):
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
            (r"\bNumber\.isFinite\b", "ES6 Number.isFinite"),
        ]
        for pat, desc in forbidden:
            self.assertIsNone(
                re.search(pat, self.hud_loop_src),
                f"Found non-ES5 syntax ({desc}) in hudScopeLoop",
            )

        # Verify threshold, local maximum gating, and bin-clamped capW
        self.assertIn("pk>3.8", self.hud_loop_src)
        self.assertIn("pk>=pkL&&pk>pkR", self.hud_loop_src)
        self.assertIn("Math.max(2,Math.min(4,Math.floor(pW*invHudBins)))", self.hud_loop_src)

        res = _run_node(
            "new Function("
            + json.dumps(self.hud_loop_src)
            + "); console.log(JSON.stringify({ok:true}));"
        )
        self.assertTrue(res["ok"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopePeakCapsBrowser(unittest.TestCase):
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

    def _open_hud_page(self, width=1280, height=800):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(200)
        page.locator("#enterB").click()
        page.wait_for_timeout(300)
        # Freeze live polling/WS updates so tests control HUD_CONS deterministically
        page.evaluate(
            """() => {
                window.poll = function() {};
                window.connect = function() {};
            }"""
        )
        return ctx, page, errors

    def _capture_caps(self, page, emitters, frames=4, dt_ms=50, reset_first=True):
        return page.evaluate(
            """(arg) => {
                var origDateNow = Date.now;
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                var simNow = 1766100000000;
                Date.now = function() { return simNow; };
                try {
                    if (arg.resetFirst && typeof window.resetHudScopeHistory === 'function') {
                        window.resetHudScopeHistory();
                    }
                    window.HUD_CONS = arg.emitters;
                    window.HUD_LAST_TS = 0;
                    var lastCaps = [];
                    CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                        if (
                            this.canvas &&
                            this.canvas.id === 'hudScopeC' &&
                            rh === 2 &&
                            typeof this.fillStyle === 'string' &&
                            this.fillStyle.indexOf('255, 255, 255') !== -1
                        ) {
                            lastCaps.push({ x: rx, y: ry, w: rw, h: rh });
                        }
                        return origFillRect.call(this, rx, ry, rw, rh);
                    };
                    for (var f = 0; f < arg.frames; f++) {
                        lastCaps = [];
                        simNow += arg.dtMs;
                        window.hudScopeLoop();
                    }
                    var pW = window.HUD_SCOPE_PLOT.pR - window.HUD_SCOPE_PLOT.pL;
                    var pxPerBin = pW / (window.HUD_BINS - 1);
                    return {
                        caps: lastCaps,
                        pW: pW,
                        pL: window.HUD_SCOPE_PLOT.pL,
                        pxPerBin: pxPerBin,
                        maxPk: Math.max.apply(null, window.HUD_PK)
                    };
                } finally {
                    CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                    Date.now = origDateNow;
                }
            }""",
            {
                "emitters": emitters,
                "frames": frames,
                "dtMs": dt_ms,
                "resetFirst": reset_first,
            },
        )

    def test_empty_noise_renders_zero_caps(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = self._capture_caps(page, [], frames=10, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res["caps"]), 0)
            self.assertLess(res["maxPk"], 3.4)
        finally:
            ctx.close()

    def test_three_emitters_and_four_strong_emitters_render_one_cap_each(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            three_emitters = [
                {"skey": "lte:1", "id": "LTE_B12", "type": "LTE CELL", "mhz": 739, "sig": -65},
                {"skey": "wifi:1", "id": "HOME_2G", "type": "WIFI", "mhz": 2437, "sig": -42},
                {"skey": "wifi:2", "id": "STUDIO_5G", "type": "WIFI", "mhz": 5240, "sig": -55},
            ]
            res3 = self._capture_caps(page, three_emitters, frames=6, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res3["caps"]), 3)
            for cap in res3["caps"]:
                self.assertEqual(cap["w"], 4)
                self.assertEqual(cap["h"], 2)

            four_strong = [
                {"skey": "lte:1", "id": "LTE_STRONG", "type": "LTE CELL", "mhz": 880, "sig": -18},
                {"skey": "wifi:1", "id": "AP_CH1", "type": "WIFI", "mhz": 2412, "sig": -20},
                {"skey": "wifi:2", "id": "AP_CH11", "type": "WIFI", "mhz": 2462, "sig": -22},
                {"skey": "wifi:3", "id": "AP_5G", "type": "WIFI", "mhz": 5745, "sig": -15},
            ]
            res4 = self._capture_caps(page, four_strong, frames=6, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res4["caps"]), 4)
            for cap in res4["caps"]:
                self.assertEqual(cap["w"], 4)
                self.assertEqual(cap["h"], 2)
        finally:
            ctx.close()

    def test_decaying_burst_ap_keeps_single_cap_without_decay_pyramid(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var simNow = 1766200000000;
                    Date.now = function() { return simNow; };
                    try {
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        var steady = [
                            { skey: "wifi:a", id: "STEADY_2G", type: "WIFI", mhz: 2412, sig: -48 },
                            { skey: "wifi:b", id: "STEADY_5G", type: "WIFI", mhz: 5240, sig: -52 }
                        ];
                        var withBurst = steady.concat([
                            { skey: "wifi:burst", id: "BURST_AP", type: "WIFI", mhz: 2462, sig: -24 }
                        ]);
                        var lastCaps = [];
                        CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                            if (
                                this.canvas &&
                                this.canvas.id === 'hudScopeC' &&
                                rh === 2 &&
                                typeof this.fillStyle === 'string' &&
                                this.fillStyle.indexOf('255, 255, 255') !== -1
                            ) {
                                lastCaps.push({ x: rx, y: ry, w: rw, h: rh });
                            }
                            return origFillRect.call(this, rx, ry, rw, rh);
                        };
                        // Saturate HUD_PK with BURST_AP present
                        window.HUD_CONS = withBurst;
                        for (var f = 0; f < 4; f++) {
                            lastCaps = [];
                            simNow += 50;
                            window.hudScopeLoop();
                        }
                        var capsDuringBurst = lastCaps.length;

                        // Remove BURST_AP and advance 20 frames (2.0s -> ~9.6 decay) so peak is still elevated
                        window.HUD_CONS = steady;
                        var decayCounts = [];
                        for (var d = 0; d < 20; d++) {
                            lastCaps = [];
                            simNow += 100;
                            window.hudScopeLoop();
                            decayCounts.push(lastCaps.length);
                        }
                        var burstBin = window.hudMapBin(2462, "WIFI");
                        return {
                            capsDuringBurst: capsDuringBurst,
                            decayCounts: decayCounts,
                            burstPkAfterDecay: window.HUD_PK[burstBin]
                        };
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["capsDuringBurst"], 3)
            self.assertGreater(res["burstPkAfterDecay"], 50.0)
            self.assertEqual(set(res["decayCounts"]), {3})
        finally:
            ctx.close()

    def test_weak_carriers_at_minus_98_and_minus_110_dbm_render_caps(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            weak_98 = [
                {"skey": "wifi:w98", "id": "WEAK_98", "type": "WIFI", "mhz": 2437, "sig": -98},
            ]
            res98 = self._capture_caps(page, weak_98, frames=4, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res98["caps"]), 1)

            weak_110 = [
                {"skey": "wifi:w110", "id": "WEAK_110", "type": "WIFI", "mhz": 5240, "sig": -110},
            ]
            res110 = self._capture_caps(page, weak_110, frames=4, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res110["caps"]), 1)
        finally:
            ctx.close()

    def test_mobile_390x844_clamps_cap_width_to_bin_spacing(self):
        ctx, page, errors = self._open_hud_page(390, 844)
        try:
            emitters = [
                {"skey": "lte:1", "id": "LTE_M", "type": "LTE CELL", "mhz": 739, "sig": -55},
                {"skey": "wifi:1", "id": "WIFI_2G", "type": "WIFI", "mhz": 2437, "sig": -38},
                {"skey": "wifi:2", "id": "WIFI_5G", "type": "WIFI", "mhz": 5240, "sig": -45},
            ]
            res = self._capture_caps(page, emitters, frames=5, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res["caps"]), 3)
            self.assertLess(res["pxPerBin"], 3.0)
            for cap in res["caps"]:
                self.assertLessEqual(cap["w"], res["pxPerBin"])
                self.assertEqual(cap["w"], 2)
                self.assertEqual(cap["h"], 2)
        finally:
            ctx.close()

    def test_boundary_bins_and_tied_plateaus_emit_single_cap(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var simNow = 1766300000000;
                    Date.now = function() { return simNow; };
                    try {
                        window.resetHudScopeHistory();
                        window.HUD_CONS = [];
                        window.HUD_LAST_TS = 0;
                        // Seed boundary bin 0, a 3-bin flat plateau at 50..52, and boundary bin HUD_BINS-1
                        window.HUD_PK[0] = 40;
                        window.HUD_PK[50] = 60;
                        window.HUD_PK[51] = 60;
                        window.HUD_PK[52] = 60;
                        window.HUD_PK[window.HUD_BINS - 1] = 45;
                        var caps = [];
                        CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                            if (
                                this.canvas &&
                                this.canvas.id === 'hudScopeC' &&
                                rh === 2 &&
                                typeof this.fillStyle === 'string' &&
                                this.fillStyle.indexOf('255, 255, 255') !== -1
                            ) {
                                caps.push({ x: rx, y: ry, w: rw, h: rh });
                            }
                            return origFillRect.call(this, rx, ry, rw, rh);
                        };
                        window.hudScopeLoop();
                        return { count: caps.length, caps: caps };
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["count"], 3)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
