#!/usr/bin/env python3
"""Static Chrome 56 ES5/CSS guardrails and Playwright audit for responsive telemetry canvases and CSS-pixel hit tests."""

import functools
import json
import os
import re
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

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
)

TARGET_VIEWPORTS = (
    (960, 600),
    (600, 960),
    (360, 640),
)

VIEW_CANVAS_MIN_HEIGHTS = {
    "hud": {"hudScopeC": 220, "tlc": 48, "spk": 120},
    "wifi": {"heatC": 140},
    "lte": {"lteC": 120, "phyBig": 160},
    "fx": {"wf": 160, "heat": 112},
    "graph": {"graphC": 360, "sigC": 140},
}

DRAWER_CANVAS_MIN_HEIGHTS = {"dwC": 130}


def _install_full_telemetry_stubs(page):
    now_s = int(time.time())
    hists = {}
    wifi_list = []
    ins_contacts = {}
    for idx in range(6):
        bssid = f"aa:bb:cc:dd:ee:0{idx + 1}"
        skey = f"w:{bssid}"
        mhz = (2412, 2437, 2462, 5180, 5240, 5745)[idx]
        rssi = -46 - idx * 6
        ssid = f"CORP-AP-0{idx + 1}"
        wifi_list.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "rssi": rssi,
                "mhz": mhz,
                "chan": (1, 6, 11, 36, 48, 149)[idx],
                "cipher": "WPA2",
                "first": now_s - 7200,
                "last": now_s - 10,
            }
        )
        ins_contacts[skey] = {
            "label": ssid,
            "kind": "wifi",
            "close": rssi,
            "last_ago": 10,
            "dwell_h": 2.0,
            "slope": 0.0,
            "mhz": mhz,
            "bssid": bssid,
            "n": 24,
            "labeled": True,
        }
        pts = []
        for b in range(20):
            pts.append([now_s - (20 - b) * 300, rssi - (b % 4)])
        hists[skey] = pts

    stage2_data = {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": len(wifi_list),
            "lte_cells": [{"pci": 101, "earfcn": 5180, "rsrp": -84}],
        },
        "watchdog": {
            "alerts": [
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s - 600)),
                    "sev": "HIGH",
                    "rule": "NEW_BSSID",
                    "data": "aa:bb:cc:dd:ee:01",
                }
            ]
        },
        "wifi": wifi_list,
        "ring": ["ring_001.bin"],
        "mib": {"dl_bw": "20MHz", "phich": "normal"},
        "paging": None,
        "phy": {"vals": [-86, -84, -82, -85]},
        "ha_ts": now_s - 30,
        "cells_n": 1,
        "gnss_n": 1,
    }

    heat_data = {
        "t0": now_s - 6 * 3600,
        "ts": now_s,
        "bucket": 300,
        "chans": [1, 6, 11, 36, 48, 149],
        "grid": {
            "1": [1, 2, 0, 3, 2, 1] * 12,
            "6": [2, 4, 3, 2, 1, 2] * 12,
            "11": [1, 1, 2, 0, 1, 1] * 12,
            "36": [0, 2, 2, 3, 1, 0] * 12,
            "48": [1, 0, 1, 2, 0, 1] * 12,
            "149": [0, 1, 0, 1, 2, 1] * 12,
        },
    }

    lte_truth_data = {
        "sim": "READY",
        "hours": 24,
        "bucket_count": 144,
        "window_start": now_s - 86400,
        "window_end": now_s,
        "mib": {"dl_bw": "20MHz", "phich": "normal"},
        "mib_ts": now_s - 60,
        "cells": [
            {
                "pci": 101,
                "earfcn": 5180,
                "n": 120,
                "active_buckets": 120,
                "bucket_runs": [[10, 129]],
                "first": now_s - 80000,
                "last": now_s - 300,
            },
            {
                "pci": 202,
                "earfcn": 1950,
                "n": 12,
                "active_buckets": 12,
                "bucket_runs": [[20, 25], [100, 105]],
                "first": now_s - 70000,
                "last": now_s - 10000,
            },
        ],
    }

    meta_data = {
        "watch": ["w:aa:bb:cc:dd:ee:01"],
        "occ": {"2.4G": 3, "SUB5": 0, "5G": 3},
        "presence_1h": 6,
    }

    def handle_route(route):
        url = route.request.url
        if "/api/stage2" in url:
            body = json.dumps(stage2_data)
        elif "/api/wifi" in url:
            body = json.dumps(wifi_list)
        elif "/api/heat" in url:
            body = json.dumps(heat_data)
        elif "/api/lte_truth" in url:
            body = json.dumps(lte_truth_data)
        elif "/api/hists" in url:
            body = json.dumps(hists)
        elif "/api/insights" in url:
            body = json.dumps({"contacts": ins_contacts})
        elif "/api/meta" in url:
            body = json.dumps(meta_data)
        elif "/api/hist" in url:
            body = json.dumps({"phy": [[now_s - 3600, -86], [now_s, -82]], "cellcounts": [[now_s - 3600, 2]]})
        elif "/api/contact" in url:
            body = json.dumps(
                {
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "facts": {"ssid": "CORP-AP-01", "bssid": "aa:bb:cc:dd:ee:01", "mhz": 2412, "rssi": -46},
                    "hist": [[now_s - 600, -48], [now_s, -46]],
                    "watch": True,
                    "note": "",
                    "active_days_7d": 2,
                }
            )
        elif "/api/exports" in url:
            body = json.dumps({"exports": [], "total": 0, "returned": 0})
        elif "/api/vault" in url or "/api/atlas" in url or "/api/actlog" in url:
            body = json.dumps([])
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)


class TestResponsiveCanvasStaticGuardrails(unittest.TestCase):
    def test_shared_helper_strict_chrome56_es5_and_css(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        style = html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertNotRegex(style, r"(?:^|[;{]\s*)gap\s*:")
        self.assertNotRegex(style, r"display\s*:\s*grid\b")
        self.assertNotRegex(style, r"aspect-ratio\s*:")
        self.assertNotRegex(style, r"(?<![a-zA-Z-])inset\s*:")
        self.assertNotIn("ResizeObserver", html)

        start = html.index("var CANVAS_CFG={")
        end = html.index("function renderWifi(){")
        helper_js = html[start:end]
        for pat, label in (
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ):
            self.assertIsNone(re.search(pat, helper_js), f"ES5 violation ({label}) in responsive canvas helper")

        self.assertIn("addEventListener(\"resize\",onCanvasResize)", helper_js)
        self.assertIn("addEventListener(\"orientationchange\",onCanvasResize)", helper_js)
        self.assertIn("Math.min(2,", helper_js)
        for cid in ("spk", "phyBig", "dwC"):
            self.assertRegex(
                helper_js,
                rf"\b{cid}\s*:\s*\{{",
                f"#{cid} missing from CANVAS_CFG",
            )

        spark_js = html[html.index("function spark(){") : html.index("function timeline(cons,alerts){")]
        lte_js = html[html.index("function renderLte(){") : html.index("function renderAlerts(){")]
        dw_js = html[html.index("function drawDW(){") : html.index("function closeDrawer(){")]
        for name, blk in (("spark", spark_js), ("renderLte", lte_js), ("drawDW", dw_js)):
            for pat, label in (
                (r"\blet\b", "let"),
                (r"\bconst\b", "const"),
                (r"=>", "arrow function"),
                (r"`", "template literal"),
                (r"\?\.", "optional chaining"),
                (r"\?\?", "nullish coalescing"),
            ):
                self.assertIsNone(re.search(pat, blk), f"ES5 violation ({label}) in {name}()")
            self.assertIn("setTransform(sz.dpr,0,0,sz.dpr,0,0)", blk, f"{name}() missing DPR setTransform")

        for forbidden in (",372,", ",432,", ",194,"):
            self.assertNotIn(forbidden, spark_js, f"Hardcoded X coordinate {forbidden} still in spark()")
        self.assertNotIn("yBot=206", lte_js, "Hardcoded yBot=206 still in renderLte()")
        for forbidden in ("xRight=840", "yBot=140", ",660,16"):
            self.assertNotIn(forbidden, dw_js, f"Hardcoded coordinate {forbidden} still in drawDW()")

        node = shutil.which("node")
        if node:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                proc = subprocess.run(
                    [node, "--check"],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, f"Script #{idx} syntax error: {proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestResponsiveCanvasSizingAndHitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_deck(self, width, height, dpr=1):
        ctx = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=dpr,
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text and "favicon" not in msg.text
            else None,
        )
        # Instrument fillText before page scripts run so we can measure every canvas font size in CSS px
        page.add_init_script(
            """(function() {
                window.__canvasFontLog = {};
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt) {
                    var cv = this.canvas;
                    if (cv && cv.id) {
                        var m = String(this.font || '').match(/(\\d+(?:\\.\\d+)?)px/);
                        if (m) {
                            var sz = parseFloat(m[1]);
                            if (!window.__canvasFontLog[cv.id]) window.__canvasFontLog[cv.id] = [];
                            window.__canvasFontLog[cv.id].push(sz);
                        }
                    }
                    return origFillText.apply(this, arguments);
                };
            })();"""
        )
        _install_full_telemetry_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof poll === 'function') poll();
                if (typeof fm === 'function') fm('graph');
                if (typeof fetchINS === 'function') fetchINS();
            }"""
        )
        page.wait_for_function("() => window.M && window.HUD_CONS && window.HUD_CONS.length > 0 && window.HISTS && Object.keys(window.HISTS).length > 0", timeout=5000)
        page.wait_for_timeout(150)
        return ctx, page, errors

    def test_all_eleven_canvases_1x_scale_min_heights_and_9px_labels(self):
        measure_js = """(cids) => {
            var out = {};
            for (var i = 0; i < cids.length; i++) {
                var id = cids[i];
                var cv = document.getElementById(id);
                var r = cv.getBoundingClientRect();
                var cs = getComputedStyle(cv);
                var contentW = r.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                var contentH = r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth);
                var fonts = window.__canvasFontLog[id] || [];
                var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                var scaleX = contentW > 0 ? (cv.width / contentW) : 0;
                var scaleY = contentH > 0 ? (cv.height / contentH) : 0;
                out[id] = {
                    attrW: cv.width,
                    attrH: cv.height,
                    contentW: contentW,
                    contentH: contentH,
                    scaleX: scaleX,
                    scaleY: scaleY,
                    minFontPx: minFont,
                    effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null
                };
            }
            return out;
        }"""
        for vw, vh in TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=1)
                try:
                    for view_name, canvas_mins in VIEW_CANVAS_MIN_HEIGHTS.items():
                        page.evaluate(
                            """(v) => {
                                setView(v);
                                if (v === 'wifi' && typeof drawHeat === 'function') drawHeat();
                                if (v === 'lte') {
                                    if (typeof renderLte === 'function') renderLte();
                                    if (typeof drawLTETruth === 'function') drawLTETruth();
                                }
                                if (v === 'fx' && typeof drawFx2 === 'function') drawFx2();
                                if (v === 'graph') {
                                    if (typeof loadGraph === 'function') loadGraph();
                                    if (typeof drawSigLab === 'function') drawSigLab(true);
                                }
                                if (v === 'hud') {
                                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                                    if (typeof spark === 'function') spark();
                                    if (typeof timeline === 'function') timeline(window._renderCons || [], (window.M && window.M.watchdog && window.M.watchdog.alerts) || []);
                                }
                            }""",
                            view_name,
                        )
                        page.wait_for_timeout(220)
                        metrics = page.evaluate(measure_js, list(canvas_mins.keys()))
                        for cid, min_h in canvas_mins.items():
                            m = metrics[cid]
                            self.assertAlmostEqual(
                                m["scaleX"],
                                1.0,
                                delta=0.02,
                                msg=f"#{cid} scaleX != 1.00 at {vw}x{vh}: {m}",
                            )
                            self.assertAlmostEqual(
                                m["scaleY"],
                                1.0,
                                delta=0.02,
                                msg=f"#{cid} scaleY != 1.00 at {vw}x{vh}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["contentH"],
                                min_h,
                                msg=f"#{cid} collapsed below {min_h}px at {vw}x{vh}: {m}",
                            )
                            self.assertIsNotNone(
                                m["effMinFontCssPx"],
                                msg=f"#{cid} drew no text labels at {vw}x{vh}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["effMinFontCssPx"],
                                9.0,
                                msg=f"#{cid} label font < 9 CSS px at {vw}x{vh}: {m}",
                            )

                    # Open contact drawer and audit #dwC
                    page.evaluate("setView('hud'); openDrawer('w:aa:bb:cc:dd:ee:01');")
                    page.wait_for_function(
                        "() => document.getElementById('drawer').style.display === 'block' && !!window.DW",
                        timeout=5000,
                    )
                    page.wait_for_timeout(150)
                    dw_metrics = page.evaluate(measure_js, list(DRAWER_CANVAS_MIN_HEIGHTS.keys()))
                    for cid, min_h in DRAWER_CANVAS_MIN_HEIGHTS.items():
                        m = dw_metrics[cid]
                        self.assertAlmostEqual(
                            m["scaleX"],
                            1.0,
                            delta=0.02,
                            msg=f"#{cid} scaleX != 1.00 at {vw}x{vh}: {m}",
                        )
                        self.assertAlmostEqual(
                            m["scaleY"],
                            1.0,
                            delta=0.02,
                            msg=f"#{cid} scaleY != 1.00 at {vw}x{vh}: {m}",
                        )
                        self.assertGreaterEqual(
                            m["contentH"],
                            min_h,
                            msg=f"#{cid} collapsed below {min_h}px at {vw}x{vh}: {m}",
                        )
                        self.assertIsNotNone(
                            m["effMinFontCssPx"],
                            msg=f"#{cid} drew no text labels at {vw}x{vh}: {m}",
                        )
                        self.assertGreaterEqual(
                            m["effMinFontCssPx"],
                            9.0,
                            msg=f"#{cid} label font < 9 CSS px at {vw}x{vh}: {m}",
                        )
                    page.evaluate("if (typeof closeDrawer === 'function') closeDrawer();")
                    self.assertEqual(errors, [], f"Console/page errors at {vw}x{vh}: {errors}")
                finally:
                    ctx.close()

    def test_hud_scope_and_graph_hit_diameters_at_least_24_css_px(self):
        for vw, vh in TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=1)
                try:
                    # 1. Measure #hudScopeC hit diameter in CSS px around peak 0
                    hud_hit = page.evaluate(
                        """() => {
                            setView('hud');
                            if (typeof hudScopeLoop === 'function') hudScopeLoop();
                            var sc = document.getElementById('hudScopeC');
                            var r = sc.getBoundingClientRect();
                            var pk = window.HUD_PEAKS[0];
                            var sx = r.width / window.HUD_SCOPE_PLOT.W;
                            var cx = r.left + pk.x * sx;
                            var cy = r.top + (window.HUD_SCOPE_PLOT.SH * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H);
                            var leftMax = 0, rightMax = 0;
                            for (var dx = 0; dx <= 40; dx++) {
                                sc.onmousemove({ clientX: cx - dx, clientY: cy });
                                if (window.HUD_HOVER === pk.c.skey) leftMax = dx;
                                sc.onmousemove({ clientX: cx + dx, clientY: cy });
                                if (window.HUD_HOVER === pk.c.skey) rightMax = dx;
                            }
                            sc.onmouseleave();
                            return { leftMax: leftMax, rightMax: rightMax, diameterCssPx: leftMax + rightMax };
                        }"""
                    )
                    self.assertGreaterEqual(
                        hud_hit["diameterCssPx"],
                        24,
                        f"#hudScopeC hit diameter < 24 CSS px at {vw}x{vh}: {hud_hit}",
                    )

                    # 2. Measure #graphC hit diameter in CSS px around node 0
                    graph_hit = page.evaluate(
                        """() => {
                            setView('graph');
                            if (typeof loadGraph === 'function') loadGraph();
                            var gc = document.getElementById('graphC');
                            var r = gc.getBoundingClientRect();
                            var nd = window.GN.nodes[0];
                            var sx = r.width / (gc._logW || gc.width);
                            var sy = r.height / (gc._logH || gc.height);
                            var cx = r.left + nd.x * sx;
                            var cy = r.top + nd.y * sy;
                            var opened = null;
                            var origOpen = window.openDrawer;
                            window.openDrawer = function(k) { opened = k; };
                            var leftMax = 0, rightMax = 0;
                            try {
                                for (var dx = 0; dx <= 40; dx++) {
                                    opened = null;
                                    gc.onclick({ clientX: cx - dx, clientY: cy });
                                    if (opened === nd.k) leftMax = dx;
                                    opened = null;
                                    gc.onclick({ clientX: cx + dx, clientY: cy });
                                    if (opened === nd.k) rightMax = dx;
                                }
                            } finally {
                                window.openDrawer = origOpen;
                            }
                            return { leftMax: leftMax, rightMax: rightMax, diameterCssPx: leftMax + rightMax };
                        }"""
                    )
                    self.assertGreaterEqual(
                        graph_hit["diameterCssPx"],
                        24,
                        f"#graphC hit diameter < 24 CSS px at {vw}x{vh}: {graph_hit}",
                    )
                    self.assertEqual(errors, [], f"Console/page errors at {vw}x{vh}: {errors}")
                finally:
                    ctx.close()

    def test_resize_and_orientation_updates_hud_wf_and_graph_layout(self):
        ctx, page, errors = self._open_deck(960, 600, dpr=1)
        try:
            before = page.evaluate(
                """() => {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var sc = document.getElementById('hudScopeC');
                    var spk = document.getElementById('spk');
                    return { w: sc.width, wfW: window.HUD_WF.width, wfH: window.HUD_WF.height, spkW: spk.width, spkCssW: spk.getBoundingClientRect().width };
                }"""
            )
            page.set_viewport_size({"width": 360, "height": 640})
            page.evaluate("window.dispatchEvent(new Event('orientationchange'));")
            page.wait_for_timeout(300)
            after = page.evaluate(
                """() => {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var sc = document.getElementById('hudScopeC');
                    var spk = document.getElementById('spk');
                    return { w: sc.width, wfW: window.HUD_WF.width, wfH: window.HUD_WF.height, spkW: spk.width, spkCssW: spk.getBoundingClientRect().width };
                }"""
            )
            self.assertLess(after["w"], before["w"])
            self.assertEqual(after["wfW"], after["w"])
            self.assertAlmostEqual(after["spkW"] / after["spkCssW"], 1.0, delta=0.02)

            # Verify #phyBig updates on LTE viewport resize
            page.evaluate("setView('lte');")
            page.wait_for_timeout(150)
            pb_narrow = page.evaluate(
                "() => { var c = document.getElementById('phyBig'); return { w: c.width, cssW: c.getBoundingClientRect().width }; }"
            )
            self.assertAlmostEqual(pb_narrow["w"] / pb_narrow["cssW"], 1.0, delta=0.02)
            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(300)
            pb_wide = page.evaluate(
                "() => { var c = document.getElementById('phyBig'); return { w: c.width, cssW: c.getBoundingClientRect().width }; }"
            )
            self.assertGreater(pb_wide["w"], pb_narrow["w"])
            self.assertAlmostEqual(pb_wide["w"] / pb_wide["cssW"], 1.0, delta=0.02)

            # Verify #dwC resizes and redraws on orientationchange while #drawer is open
            page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
            page.wait_for_function(
                "() => document.getElementById('drawer').style.display === 'block' && !!window.DW",
                timeout=5000,
            )
            page.wait_for_timeout(150)
            dw_wide = page.evaluate(
                "() => { var c = document.getElementById('dwC'); return { w: c.width, cssW: c.getBoundingClientRect().width }; }"
            )
            self.assertAlmostEqual(dw_wide["w"] / dw_wide["cssW"], 1.0, delta=0.02)
            page.set_viewport_size({"width": 360, "height": 640})
            page.evaluate("window.dispatchEvent(new Event('orientationchange'));")
            page.wait_for_timeout(300)
            dw_narrow = page.evaluate(
                "() => { var c = document.getElementById('dwC'); return { w: c.width, cssW: c.getBoundingClientRect().width }; }"
            )
            self.assertLess(dw_narrow["w"], dw_wide["w"])
            self.assertAlmostEqual(dw_narrow["w"] / dw_narrow["cssW"], 1.0, delta=0.02)
            page.evaluate("if (typeof closeDrawer === 'function') closeDrawer();")

            # Verify graph re-layouts cleanly on width change
            page.evaluate("setView('graph'); if (typeof loadGraph === 'function') loadGraph();")
            page.wait_for_timeout(150)
            g_narrow = page.evaluate("() => ({ w: document.getElementById('graphC').width, lw: window.GN.layoutW })")
            self.assertEqual(g_narrow["w"], g_narrow["lw"])

            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(300)
            g_wide = page.evaluate("() => ({ w: document.getElementById('graphC').width, lw: window.GN.layoutW })")
            self.assertGreater(g_wide["w"], g_narrow["w"])
            self.assertEqual(g_wide["w"], g_wide["lw"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_dpr_scaling_capped_at_2x(self):
        for dpr, expected_ratio in ((2, 2.0), (3, 2.0)):
            with self.subTest(dpr=dpr):
                ctx, page, errors = self._open_deck(600, 960, dpr=dpr)
                try:
                    m_hud = page.evaluate(
                        """() => {
                            setView('hud');
                            if (typeof spark === 'function') spark();
                            var out = {};
                            ['hudScopeC', 'spk'].forEach(function(id) {
                                var c = document.getElementById(id);
                                var r = c.getBoundingClientRect();
                                out[id] = { attrW: c.width, cssW: r.width, dprUsed: c._dpr };
                            });
                            return out;
                        }"""
                    )
                    for cid in ("hudScopeC", "spk"):
                        self.assertEqual(m_hud[cid]["dprUsed"], expected_ratio, f"#{cid} dprUsed at dpr={dpr}")
                        self.assertAlmostEqual(
                            m_hud[cid]["attrW"] / m_hud[cid]["cssW"],
                            expected_ratio,
                            delta=0.03,
                            msg=f"#{cid} backing ratio at dpr={dpr}: {m_hud[cid]}",
                        )

                    page.evaluate("setView('lte');")
                    page.wait_for_timeout(150)
                    m_lte = page.evaluate(
                        """() => {
                            var c = document.getElementById('phyBig');
                            var r = c.getBoundingClientRect();
                            return { attrW: c.width, cssW: r.width, dprUsed: c._dpr };
                        }"""
                    )
                    self.assertEqual(m_lte["dprUsed"], expected_ratio, f"#phyBig dprUsed at dpr={dpr}")
                    self.assertAlmostEqual(
                        m_lte["attrW"] / m_lte["cssW"],
                        expected_ratio,
                        delta=0.03,
                        msg=f"#phyBig backing ratio at dpr={dpr}: {m_lte}",
                    )

                    page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
                    page.wait_for_function(
                        "() => document.getElementById('drawer').style.display === 'block' && !!window.DW",
                        timeout=5000,
                    )
                    page.wait_for_timeout(150)
                    m_dw = page.evaluate(
                        """() => {
                            var c = document.getElementById('dwC');
                            var r = c.getBoundingClientRect();
                            return { attrW: c.width, cssW: r.width, dprUsed: c._dpr };
                        }"""
                    )
                    self.assertEqual(m_dw["dprUsed"], expected_ratio, f"#dwC dprUsed at dpr={dpr}")
                    self.assertAlmostEqual(
                        m_dw["attrW"] / m_dw["cssW"],
                        expected_ratio,
                        delta=0.03,
                        msg=f"#dwC backing ratio at dpr={dpr}: {m_dw}",
                    )
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
