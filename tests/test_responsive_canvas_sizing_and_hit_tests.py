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
    "hud": {"hudScopeC": 220, "tlc": 48, "spk": 112},
    "wifi": {"heatC": 140},
    "lte": {"lteC": 120, "phyBig": 160},
    "fx": {"wf": 160, "heat": 112},
    "graph": {"graphC": 360, "sigC": 140},
}

DRAWER_CANVAS_MIN_HEIGHTS = {
    "dwC": 140,
}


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
        for cid in ("spk:", "phyBig:", "dwC:"):
            self.assertIn(cid, helper_js, f"{cid} must be registered in CANVAS_CFG")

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
        # Instrument fillText before page scripts run so we can measure every canvas font size and text bounds in CSS px
        page.add_init_script(
            """(function() {
                window.__canvasFontLog = {};
                window.__canvasTextLog = {};
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                    var cv = this.canvas;
                    if (cv && cv.id) {
                        var m = String(this.font || '').match(/(\\d+(?:\\.\\d+)?)px/);
                        if (m) {
                            var sz = parseFloat(m[1]);
                            if (!window.__canvasFontLog[cv.id]) window.__canvasFontLog[cv.id] = [];
                            window.__canvasFontLog[cv.id].push(sz);
                        }
                        var w = this.measureText ? this.measureText(String(txt)).width : String(txt).length * 6;
                        if (!window.__canvasTextLog[cv.id]) window.__canvasTextLog[cv.id] = [];
                        window.__canvasTextLog[cv.id].push({
                            txt: String(txt),
                            x: x,
                            y: y,
                            w: w,
                            logW: cv._logW || cv.width,
                            logH: cv._logH || cv.height
                        });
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
        for vw, vh in TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=1)
                try:
                    for view_name, canvas_mins in VIEW_CANVAS_MIN_HEIGHTS.items():
                        page.evaluate(
                            """(v) => {
                                window.__canvasFontLog = {};
                                window.__canvasTextLog = {};
                                setView(v);
                                if (v === 'wifi' && typeof drawHeat === 'function') drawHeat();
                                if (v === 'lte') {
                                    if (typeof drawLTETruth === 'function') drawLTETruth();
                                    if (typeof renderLte === 'function') renderLte();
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
                        metrics = page.evaluate(
                            """(cids) => {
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
                                    var logW = cv._logW || cv.width;
                                    var logH = cv._logH || cv.height;
                                    var scaleX = contentW > 0 ? (logW / contentW) : 0;
                                    var scaleY = contentH > 0 ? (logH / contentH) : 0;
                                    out[id] = {
                                        attrW: cv.width,
                                        attrH: cv.height,
                                        logW: logW,
                                        logH: logH,
                                        contentW: contentW,
                                        contentH: contentH,
                                        scaleX: scaleX,
                                        scaleY: scaleY,
                                        minFontPx: minFont,
                                        effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null,
                                        texts: window.__canvasTextLog[id] || []
                                    };
                                }
                                return out;
                            }""",
                            list(canvas_mins.keys()),
                        )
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
                            if cid in ("spk", "phyBig"):
                                for t in m["texts"]:
                                    self.assertGreaterEqual(t["x"], -1, f"#{cid} text clipped left at {vw}x{vh}: {t}")
                                    self.assertLessEqual(t["x"] + t["w"], t["logW"] + 2, f"#{cid} text clipped right at {vw}x{vh}: {t}")
                                    self.assertGreaterEqual(t["y"], 0, f"#{cid} text clipped top at {vw}x{vh}: {t}")
                                    self.assertLessEqual(t["y"], t["logH"] + 1, f"#{cid} text clipped bottom at {vw}x{vh}: {t}")

                    # Verify #dwC inside contact drawer
                    page.evaluate(
                        """() => {
                            window.__canvasFontLog = {};
                            window.__canvasTextLog = {};
                            if (typeof openDrawer === 'function') openDrawer('w:aa:bb:cc:dd:ee:01');
                        }"""
                    )
                    page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                    page.wait_for_timeout(150)
                    dw_m = page.evaluate(
                        """() => {
                            var cv = document.getElementById('dwC');
                            var r = cv.getBoundingClientRect();
                            var cs = getComputedStyle(cv);
                            var contentW = r.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                            var contentH = r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth);
                            var fonts = window.__canvasFontLog['dwC'] || [];
                            var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                            var logW = cv._logW || cv.width;
                            var logH = cv._logH || cv.height;
                            var scaleX = contentW > 0 ? (logW / contentW) : 0;
                            var scaleY = contentH > 0 ? (logH / contentH) : 0;
                            return {
                                attrW: cv.width,
                                attrH: cv.height,
                                logW: logW,
                                logH: logH,
                                contentW: contentW,
                                contentH: contentH,
                                scaleX: scaleX,
                                scaleY: scaleY,
                                minFontPx: minFont,
                                effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null,
                                texts: window.__canvasTextLog['dwC'] || []
                            };
                        }"""
                    )
                    self.assertAlmostEqual(dw_m["scaleX"], 1.0, delta=0.02, msg=f"#dwC scaleX != 1.00 at {vw}x{vh}: {dw_m}")
                    self.assertAlmostEqual(dw_m["scaleY"], 1.0, delta=0.02, msg=f"#dwC scaleY != 1.00 at {vw}x{vh}: {dw_m}")
                    self.assertGreaterEqual(dw_m["contentH"], DRAWER_CANVAS_MIN_HEIGHTS["dwC"], msg=f"#dwC collapsed at {vw}x{vh}: {dw_m}")
                    self.assertIsNotNone(dw_m["effMinFontCssPx"], msg=f"#dwC drew no text labels at {vw}x{vh}: {dw_m}")
                    self.assertGreaterEqual(dw_m["effMinFontCssPx"], 9.0, msg=f"#dwC label font < 9 CSS px at {vw}x{vh}: {dw_m}")
                    for t in dw_m["texts"]:
                        self.assertGreaterEqual(t["x"], -1, f"#dwC text clipped left at {vw}x{vh}: {t}")
                        self.assertLessEqual(t["x"] + t["w"], t["logW"] + 2, f"#dwC text clipped right at {vw}x{vh}: {t}")
                        self.assertGreaterEqual(t["y"], 0, f"#dwC text clipped top at {vw}x{vh}: {t}")
                        self.assertLessEqual(t["y"], t["logH"] + 1, f"#dwC text clipped bottom at {vw}x{vh}: {t}")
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
                    return { w: sc.width, wfW: window.HUD_WF.width, wfH: window.HUD_WF.height, spkW: spk.width };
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
                    return { w: sc.width, wfW: window.HUD_WF.width, wfH: window.HUD_WF.height, spkW: spk.width };
                }"""
            )
            self.assertLess(after["w"], before["w"])
            self.assertEqual(after["wfW"], after["w"])
            self.assertLess(after["spkW"], before["spkW"])

            # Verify #phyBig resizes on viewport change
            page.evaluate("setView('lte');")
            page.wait_for_timeout(150)
            pb_narrow = page.evaluate("() => document.getElementById('phyBig').width")
            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(300)
            pb_wide = page.evaluate("() => document.getElementById('phyBig').width")
            self.assertGreater(pb_wide, pb_narrow)

            # Verify #dwC resizes when #drawer is open and viewport changes
            page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
            page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
            page.wait_for_timeout(150)
            dw_wide = page.evaluate("() => document.getElementById('dwC').width")
            page.set_viewport_size({"width": 360, "height": 640})
            page.evaluate("window.dispatchEvent(new Event('resize'));")
            page.wait_for_timeout(300)
            dw_narrow = page.evaluate("() => document.getElementById('dwC').width")
            self.assertLess(dw_narrow, dw_wide)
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
            for vw, vh in TARGET_VIEWPORTS:
                with self.subTest(dpr=dpr, viewport=f"{vw}x{vh}"):
                    ctx, page, errors = self._open_deck(vw, vh, dpr=dpr)
                    try:
                        # HUD: #hudScopeC and #spk
                        hud_m = page.evaluate(
                            """() => {
                                var ids = ['hudScopeC', 'spk'];
                                var out = {};
                                for (var i = 0; i < ids.length; i++) {
                                    var cv = document.getElementById(ids[i]);
                                    var r = cv.getBoundingClientRect();
                                    out[ids[i]] = {
                                        attrW: cv.width,
                                        attrH: cv.height,
                                        logW: cv._logW,
                                        logH: cv._logH,
                                        cssW: r.width,
                                        cssH: r.height,
                                        dprUsed: cv._dpr
                                    };
                                }
                                return out;
                            }"""
                        )
                        for cid in ("hudScopeC", "spk"):
                            m = hud_m[cid]
                            self.assertEqual(m["dprUsed"], expected_ratio, f"#{cid} dprUsed at {vw}x{vh}@dpr{dpr}: {m}")
                            self.assertAlmostEqual(m["logW"] / m["cssW"], 1.0, delta=0.02, msg=f"#{cid} logW/cssW: {m}")
                            self.assertAlmostEqual(m["attrW"] / m["cssW"], expected_ratio, delta=0.03, msg=f"#{cid} attrW/cssW: {m}")

                        # LTE: #phyBig
                        page.evaluate("setView('lte');")
                        page.wait_for_timeout(150)
                        pb_m = page.evaluate(
                            """() => {
                                var cv = document.getElementById('phyBig');
                                var r = cv.getBoundingClientRect();
                                return { attrW: cv.width, logW: cv._logW, cssW: r.width, dprUsed: cv._dpr };
                            }"""
                        )
                        self.assertEqual(pb_m["dprUsed"], expected_ratio, f"#phyBig dprUsed at {vw}x{vh}@dpr{dpr}: {pb_m}")
                        self.assertAlmostEqual(pb_m["logW"] / pb_m["cssW"], 1.0, delta=0.02, msg=f"#phyBig logW/cssW: {pb_m}")
                        self.assertAlmostEqual(pb_m["attrW"] / pb_m["cssW"], expected_ratio, delta=0.03, msg=f"#phyBig attrW/cssW: {pb_m}")

                        # Drawer: #dwC
                        page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
                        page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                        page.wait_for_timeout(150)
                        dw_m = page.evaluate(
                            """() => {
                                var cv = document.getElementById('dwC');
                                var r = cv.getBoundingClientRect();
                                return { attrW: cv.width, logW: cv._logW, cssW: r.width, dprUsed: cv._dpr };
                            }"""
                        )
                        self.assertEqual(dw_m["dprUsed"], expected_ratio, f"#dwC dprUsed at {vw}x{vh}@dpr{dpr}: {dw_m}")
                        self.assertAlmostEqual(dw_m["logW"] / dw_m["cssW"], 1.0, delta=0.02, msg=f"#dwC logW/cssW: {dw_m}")
                        self.assertAlmostEqual(dw_m["attrW"] / dw_m["cssW"], expected_ratio, delta=0.03, msg=f"#dwC attrW/cssW: {dw_m}")
                        self.assertEqual(errors, [])
                    finally:
                        ctx.close()


if __name__ == "__main__":
    unittest.main()
