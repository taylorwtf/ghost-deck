"""Regression and profiling tests for throttled canvas loops, static caches, and dirty checks."""

import functools
import json
import os
import re
import threading
import time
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
)
from tests.test_terrain_and_boot_perf import _extract_function_body


def _make_25_emitter_stage2():
    now_s = int(time.time())
    wifi = []
    # Spread 25 emitters across 2.4 GHz and 5 GHz bands
    freqs_2g = [2412, 2417, 2422, 2427, 2432, 2437, 2442, 2447, 2452, 2457, 2462, 2467, 2472]
    freqs_5g = [5180, 5200, 5220, 5240, 5260, 5280, 5300, 5500, 5540, 5660, 5745, 5825]
    all_freqs = freqs_2g + freqs_5g
    for i, mhz in enumerate(all_freqs[:25]):
        wifi.append(
            {
                "bssid": f"aa:bb:cc:dd:ee:{i:02x}",
                "ssid": f"EMITTER-{i+1:02d}",
                "rssi": -42 - (i % 45),
                "mhz": mhz,
                "last": now_s,
            }
        )
    return {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": len(wifi),
            "lte_cells": [
                {"pci": 101, "earfcn": 5230, "rsrp": -76},
                {"pci": 202, "earfcn": 1575, "rsrp": -82},
            ],
        },
        "watchdog": {"alerts": []},
        "wifi": wifi,
        "ring": ["ring_001.bin"],
        "mib": None,
        "paging": None,
        "phy": None,
        "ha_ts": None,
        "cells_n": 2,
        "gnss_n": 1,
    }


def _make_field_payload_with_events():
    now_s = int(time.time())
    mins = 1440
    row_2g = " " * 1100 + "S" * 340
    row_5g = " " * 900 + "W" * 540
    row_lte = " " * 1000 + "U" * 440
    evts = [
        {"t": now_s - (30 + i * 25) * 60, "mhz": 2412 + (i % 10) * 5, "kind": "deauth"}
        for i in range(20)
    ]
    evts.append({"t": now_s - 5 * 60, "mhz": 1805.0, "kind": "sib_change"})
    return {
        "t0": now_s - mins * 60,
        "t1": now_s,
        "mins": mins,
        "keys": [
            {"k": "c:101", "kind": "lte", "mhz": 746.0, "label": "PCI 101 B13", "row": row_lte},
            {"k": "w:aa:bb:cc:dd:ee:00", "kind": "wifi", "mhz": 2437.0, "label": "EMITTER-01", "row": row_2g},
            {"k": "w:aa:bb:cc:dd:ee:01", "kind": "wifi", "mhz": 5180.0, "label": "EMITTER-02", "row": row_5g},
        ],
        "evts": evts,
        "watch": ["c:101"],
    }


_PORTRAIT_ASSET_URL = "/assets/operator_hud.webp"


def _install_benchmark_stubs(page):
    stage2 = _make_25_emitter_stage2()
    field = _make_field_payload_with_events()
    prov = {
        "fix_n": 12,
        "streak": 0,
        "nofix_n": 0,
        "last_fix_ts": int(time.time()) - 4,
        "ring_n": 4,
        "talk_n": 1,
        "alerts_n": 2,
    }
    op_list = {
        "grok_ready": False,
        "active": {
            "name": "RECON01",
            "portrait": _PORTRAIT_ASSET_URL,
            "video": "",
            "source": "local",
        },
        "items": [
            {
                "name": "RECON01",
                "portrait": _PORTRAIT_ASSET_URL,
                "video": "",
                "source": "local",
            }
        ],
    }

    def handle_route(route):
        url = route.request.url
        if "/api/stage2" in url:
            body = json.dumps(stage2)
        elif "/api/wifi" in url:
            body = json.dumps(stage2["wifi"])
        elif "/api/field_prov" in url:
            body = json.dumps(prov)
        elif "/api/field" in url:
            body = json.dumps(field)
        elif "/api/operator/list" in url:
            body = json.dumps(op_list)
        elif "/api/insights" in url:
            body = json.dumps({"contacts": {}})
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)


class TestCanvasLoopThrottlingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_precomputed_gaussian_lut_and_typed_arrays(self):
        self.assertIn("var GAUSS_11=", self.html)
        self.assertIn("var HUD_CUR=(typeof Float32Array===\"function\")?new Float32Array(HUD_BINS):new Array(HUD_BINS);", self.html)
        self.assertIn("var bootTarget=(typeof Float32Array===\"function\")?new Float32Array(BINS):new Array(BINS);", self.html)

        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        tick_body = _extract_function_body(self.html, "function tick()")
        self.assertNotIn("Math.exp", hud_body)
        self.assertNotIn("Math.exp", tick_body)
        self.assertIn("GAUSS_11[", hud_body)
        self.assertIn("GAUSS_11[", tick_body)

    def test_static_caches_and_clamped_boot_dt(self):
        self.assertIn("function buildHudStatic(", self.html)
        self.assertIn("function rebuildFieldEvtCache()", self.html)
        self.assertIn("function ensureOpBg(", self.html)
        self.assertIn("function ensureOpPort(", self.html)

        tick_body = _extract_function_body(self.html, "function tick()")
        self.assertNotIn("var dt=0.0167,", tick_body)
        self.assertIn("if(dt<0.008)dt=0.008;else if(dt>0.05)dt=0.05;", tick_body)

    def test_all_modified_loops_strict_es5(self):
        funcs = [
            "function buildHudStatic(",
            "function hudScopeLoop()",
            "function rebuildFieldEvtCache()",
            "function fieldLoop()",
            "function tick()",
            "function drawOpRig()",
        ]
        es6_patterns = [
            (r"\b(?:let|const)\s+", "let/const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
        ]
        for sig in funcs:
            body = _extract_function_body(self.html, sig)
            for pattern, label in es6_patterns:
                self.assertIsNone(
                    re.search(pattern, body),
                    f"ES6 construct ({label}) found in {sig}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestCanvasLoopThrottlingBrowser(unittest.TestCase):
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

    def _new_page(self, init_js=None):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_benchmark_stubs(page)
        if init_js:
            page.add_init_script(init_js)
        page.goto(self.base_url, wait_until="load")
        return ctx, page, errors

    def test_hud_raf_budget_rate_view_gating_and_visibility(self):
        init_js = """
        (function() {
            window.__prof = {
                rec: false,
                hidden: false,
                rafCounts: {},
                rafMs: {},
                hudStaticTextCalls: 0
            };
            Object.defineProperty(document, 'hidden', {
                configurable: true,
                get: function() { return window.__prof.hidden; }
            });
            var origRAF = window.requestAnimationFrame.bind(window);
            window.requestAnimationFrame = function(cb) {
                var name = (cb && cb.name) || 'anon';
                return origRAF(function(ts) {
                    if (window.__prof.rec) {
                        var t0 = performance.now();
                        cb(ts);
                        var dt = performance.now() - t0;
                        window.__prof.rafCounts[name] = (window.__prof.rafCounts[name] || 0) + 1;
                        window.__prof.rafMs[name] = (window.__prof.rafMs[name] || 0) + dt;
                        return;
                    }
                    cb(ts);
                });
            };
        })();
        """
        ctx, page, errors = self._new_page(init_js=init_js)
        try:
            # Enter HUD and let boot morph finish and 25-emitter data + fonts + portrait settle
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_function(
                "typeof HUD_CONS !== 'undefined' && HUD_CONS.length >= 25 && "
                "document.getElementById('opState').textContent.indexOf('TRACKING') === 0"
            )
            page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
            page.wait_for_timeout(600)

            # 1. Measure active HUD over 2 seconds (25-emitter benchmark, pure RAF timing)
            page.evaluate(
                """() => {
                    window.__prof.rafCounts = {};
                    window.__prof.rafMs = {};
                    window.__prof.rec = true;
                }"""
            )
            page.wait_for_timeout(2000)
            hud_stats = page.evaluate(
                """() => {
                    window.__prof.rec = false;
                    return {
                        rafCounts: window.__prof.rafCounts,
                        rafMs: window.__prof.rafMs,
                        consLen: HUD_CONS.length
                    };
                }"""
            )
            # Separate short audit confirming static axis/chrome text is blitted from HUD_STATIC
            static_text_calls = page.evaluate(
                """() => new Promise(function(resolve) {
                    var cnt = 0;
                    var orig = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(text) {
                        if (this.canvas && this.canvas.id === 'hudScopeC') {
                            var s = String(text);
                            if (s === '-10' || s === '-35' || s === '-60' || s === '-85' || s === '-110' ||
                                s.indexOf('BAND A') === 0 || s === 'WF' || s === '10s') {
                                cnt++;
                            }
                        }
                        return orig.apply(this, arguments);
                    };
                    setTimeout(function() {
                        CanvasRenderingContext2D.prototype.fillText = orig;
                        resolve(cnt);
                    }, 250);
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreaterEqual(hud_stats["consLen"], 25)
            hud_raf_count = hud_stats["rafCounts"].get("hudScopeLoop", 0)
            op_raf_count = hud_stats["rafCounts"].get("drawOpRig", 0)
            combined_raf_per_s = (hud_raf_count + op_raf_count) / 2.0
            hud_js_ms_per_s = (
                hud_stats["rafMs"].get("hudScopeLoop", 0.0)
                + hud_stats["rafMs"].get("drawOpRig", 0.0)
            ) / 2.0

            self.assertGreater(hud_raf_count, 10, f"Expected active hudScopeLoop, got {hud_raf_count}")
            self.assertGreater(op_raf_count, 10, f"Expected active drawOpRig, got {op_raf_count}")
            self.assertLessEqual(
                combined_raf_per_s,
                32.0,
                f"Expected combined HUD RAF <= 30/s (with timing slack), got {combined_raf_per_s:.1f}/s",
            )
            self.assertLessEqual(
                hud_js_ms_per_s,
                12.0,
                f"Expected HUD RAF JS time <= 12 ms/s, got {hud_js_ms_per_s:.2f} ms/s",
            )
            self.assertEqual(
                static_text_calls,
                0,
                "Expected zero static axis/chrome fillText calls on steady-state hudScopeC frames",
            )

            # 2. Switch from HUD to Field -> both hudScopeLoop and drawOpRig must stop completely
            page.evaluate("setView('field');")
            page.wait_for_timeout(150)
            page.evaluate(
                """() => {
                    window.__prof.rafCounts = {};
                    window.__prof.rec = true;
                }"""
            )
            page.wait_for_timeout(450)
            field_tab_counts = page.evaluate(
                """() => {
                    window.__prof.rec = false;
                    return window.__prof.rafCounts;
                }"""
            )
            self.assertEqual(field_tab_counts.get("hudScopeLoop", 0), 0)
            self.assertEqual(field_tab_counts.get("drawOpRig", 0), 0)

            # 3. Switch back to HUD -> both loops resume
            page.evaluate("setView('hud');")
            page.wait_for_timeout(50)
            page.evaluate(
                """() => {
                    window.__prof.rafCounts = {};
                    window.__prof.rec = true;
                }"""
            )
            page.wait_for_timeout(350)
            resumed_counts = page.evaluate(
                """() => {
                    window.__prof.rec = false;
                    return window.__prof.rafCounts;
                }"""
            )
            self.assertGreaterEqual(resumed_counts.get("hudScopeLoop", 0), 2)
            self.assertGreaterEqual(resumed_counts.get("drawOpRig", 0), 2)

            # 4. Hide document -> all active loops pause (0 RAF)
            page.evaluate(
                """() => {
                    window.__prof.hidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__prof.rafCounts = {};
                    window.__prof.rec = true;
                }"""
            )
            page.wait_for_timeout(350)
            hidden_counts = page.evaluate(
                """() => {
                    window.__prof.rec = false;
                    return window.__prof.rafCounts;
                }"""
            )
            self.assertEqual(hidden_counts.get("hudScopeLoop", 0), 0)
            self.assertEqual(hidden_counts.get("drawOpRig", 0), 0)
            self.assertEqual(hidden_counts.get("fieldLoop", 0), 0)

            # 5. Unhide document -> active HUD loops resume
            page.evaluate(
                """() => {
                    window.__prof.hidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__prof.rafCounts = {};
                    window.__prof.rec = true;
                }"""
            )
            page.wait_for_timeout(350)
            visible_counts = page.evaluate(
                """() => {
                    window.__prof.rec = false;
                    return window.__prof.rafCounts;
                }"""
            )
            self.assertGreaterEqual(visible_counts.get("hudScopeLoop", 0), 2)
            self.assertGreaterEqual(visible_counts.get("drawOpRig", 0), 2)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_op_rig_zero_dom_writes_and_zero_portrait_rescales_in_steady_state(self):
        init_js = """
        (function() {
            window.__opAudit = {
                rec: false,
                domWrites: 0,
                portraitRescales: 0,
                opFrames: 0
            };
            var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
            CanvasRenderingContext2D.prototype.drawImage = function(img) {
                if (window.__opAudit.rec && this.canvas && this.canvas.id === 'opCanvas') {
                    // Rescaling calls pass (img, dx, dy, dw, dh) or draw directly from HTMLImageElement
                    if (img instanceof HTMLImageElement || arguments.length >= 5) {
                        window.__opAudit.portraitRescales++;
                    }
                }
                return origDrawImage.apply(this, arguments);
            };
            var origClear = CanvasRenderingContext2D.prototype.clearRect;
            CanvasRenderingContext2D.prototype.clearRect = function() {
                if (window.__opAudit.rec && this.canvas && this.canvas.id === 'opCanvas') {
                    window.__opAudit.opFrames++;
                }
                return origClear.apply(this, arguments);
            };
        })();
        """
        ctx, page, errors = self._new_page(init_js=init_js)
        try:
            page.wait_for_timeout(250)
            page.locator("#enterB").click()
            page.wait_for_function(
                "typeof HUD_CONS !== 'undefined' && HUD_CONS.length >= 25 && "
                "document.getElementById('opState').textContent.indexOf('TRACKING') === 0"
            )
            page.wait_for_timeout(300)

            # Attach MutationObserver to opPeak, opFocus, opState after initial bio values populate
            page.evaluate(
                """() => {
                    var ids = ['opPeak', 'opFocus', 'opState'];
                    var mo = new MutationObserver(function(muts) {
                        if (window.__opAudit.rec) window.__opAudit.domWrites += muts.length;
                    });
                    for (var i = 0; i < ids.length; i++) {
                        var el = document.getElementById(ids[i]);
                        if (el) mo.observe(el, {childList: true, characterData: true, attributes: true, subtree: true});
                    }
                    window.__opAudit.domWrites = 0;
                    window.__opAudit.portraitRescales = 0;
                    window.__opAudit.opFrames = 0;
                    window.__opAudit.rec = true;
                }"""
            )
            page.wait_for_timeout(900)
            audit = page.evaluate(
                """() => {
                    window.__opAudit.rec = false;
                    return {
                        domWrites: window.__opAudit.domWrites,
                        portraitRescales: window.__opAudit.portraitRescales,
                        opFrames: window.__opAudit.opFrames,
                        peakText: document.getElementById('opPeak').textContent,
                        stateText: document.getElementById('opState').textContent
                    };
                }"""
            )
            self.assertEqual(errors, [])
            self.assertGreaterEqual(audit["opFrames"], 6)
            self.assertEqual(audit["domWrites"], 0, f"Expected 0 DOM writes on unchanged bio values, got {audit}")
            self.assertEqual(audit["portraitRescales"], 0, f"Expected 0 full-portrait rescales, got {audit}")
            self.assertIn("dBm", audit["peakText"])
            self.assertIn("TRACKING", audit["stateText"])
        finally:
            ctx.close()

    def test_field_fill_rate_and_static_evt_cache(self):
        init_js = """
        (function() {
            window.__fieldAudit = {
                rec: false,
                pixelsBlitted: 0,
                paints: 0,
                evtMarkerFillRects: 0
            };
            var origClear = CanvasRenderingContext2D.prototype.clearRect;
            CanvasRenderingContext2D.prototype.clearRect = function(x, y, w, h) {
                if (window.__fieldAudit.rec && this.canvas && this.canvas.id === 'field') {
                    window.__fieldAudit.paints++;
                }
                return origClear.apply(this, arguments);
            };
            var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
            CanvasRenderingContext2D.prototype.drawImage = function(img) {
                if (window.__fieldAudit.rec && this.canvas && this.canvas.id === 'field') {
                    var w = arguments.length === 9 ? arguments[7] : (arguments.length === 5 ? arguments[3] : img.width);
                    var h = arguments.length === 9 ? arguments[8] : (arguments.length === 5 ? arguments[4] : img.height);
                    window.__fieldAudit.pixelsBlitted += (w * h);
                }
                return origDrawImage.apply(this, arguments);
            };
            var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                if (window.__fieldAudit.rec && this.canvas && this.canvas.id === 'field' && w === 6 && h === 6) {
                    window.__fieldAudit.evtMarkerFillRects++;
                }
                return origFillRect.apply(this, arguments);
            };
        })();
        """
        ctx, page, errors = self._new_page(init_js=init_js)
        try:
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none'; setView('field');")
            page.wait_for_function("typeof F !== 'undefined' && F !== null && FIMG !== null")
            page.wait_for_timeout(200)

            page.evaluate(
                """() => {
                    window.__fieldAudit.pixelsBlitted = 0;
                    window.__fieldAudit.paints = 0;
                    window.__fieldAudit.evtMarkerFillRects = 0;
                    window.__fieldAudit.rec = true;
                }"""
            )
            page.wait_for_timeout(1500)
            audit = page.evaluate(
                """() => {
                    window.__fieldAudit.rec = false;
                    return {
                        pixelsBlitted: window.__fieldAudit.pixelsBlitted,
                        paints: window.__fieldAudit.paints,
                        evtMarkerFillRects: window.__fieldAudit.evtMarkerFillRects,
                        FW: FW,
                        FH: FH
                    };
                }"""
            )
            self.assertEqual(errors, [])
            mp_per_s = audit["pixelsBlitted"] / 1e6 / 1.5
            self.assertGreaterEqual(audit["paints"], 10, f"Expected smooth Field repaints, got {audit['paints']}")
            self.assertLessEqual(
                mp_per_s,
                27.0,
                f"Expected Field fill rate <= 27 MP/s, got {mp_per_s:.2f} MP/s ({audit})",
            )
            self.assertEqual(
                audit["evtMarkerFillRects"],
                0,
                "Expected static FL.evt markers to be blitted from offscreen cache, not drawn via 6x6 fillRect per tick",
            )
        finally:
            ctx.close()

    def test_boot_patrol_throttling_and_clamped_dt_under_20fps(self):
        init_js = """
        (function() {
            window.__bootAudit = {
                rec: false,
                ticks: 0,
                hidden: false
            };
            Object.defineProperty(document, 'hidden', {
                configurable: true,
                get: function() { return window.__bootAudit.hidden; }
            });
            var origRAF = window.requestAnimationFrame.bind(window);
            window.requestAnimationFrame = function(cb) {
                return origRAF(function(ts) {
                    if (cb && cb.name === 'tick' && window.__bootAudit.rec) {
                        window.__bootAudit.ticks++;
                    }
                    cb(ts);
                });
            };
        })();
        """
        ctx, page, errors = self._new_page(init_js=init_js)
        try:
            # Wait past the 1.48s initial acquisition sweep into steady-state boot patrol
            page.wait_for_timeout(1700)
            page.evaluate("window.__bootAudit.ticks = 0; window.__bootAudit.rec = true;")
            page.wait_for_timeout(1000)
            patrol_ticks = page.evaluate("window.__bootAudit.rec = false; window.__bootAudit.ticks;")
            self.assertEqual(errors, [])
            self.assertGreaterEqual(patrol_ticks, 16, f"Expected >= 16 Hz boot patrol, got {patrol_ticks}")
            self.assertLessEqual(patrol_ticks, 34, f"Expected <= 30 Hz boot patrol (with slack), got {patrol_ticks}")

            # Hide document -> boot tick pauses completely
            page.evaluate(
                """() => {
                    window.__bootAudit.hidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__bootAudit.ticks = 0;
                    window.__bootAudit.rec = true;
                }"""
            )
            page.wait_for_timeout(300)
            hidden_ticks = page.evaluate("window.__bootAudit.rec = false; window.__bootAudit.ticks;")
            self.assertEqual(hidden_ticks, 0, f"Expected 0 boot ticks when hidden, got {hidden_ticks}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
