"""Browser and static verification for #bootCanvas sync, exit morph, and #v-field flex-fit."""

import functools
import json
import os
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_field_payload():
    now_s = int(time.time())
    mins = 1440
    # Populate a strong Wi-Fi emitter at 2437 MHz active across the last 2 hours
    row_chars = ["."] * mins
    for idx in range(mins - 120, mins):
        row_chars[idx] = chr(140 - 48)  # -48 dBm
    row_str = "".join(row_chars)
    return {
        "t1": now_s,
        "mins": mins,
        "keys": [
            {
                "k": "wifi:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 2437,
                "label": "CORP-AP-01",
                "row": row_str,
            }
        ],
        "evts": [],
        "watch": ["wifi:aa:bb:cc:dd:ee:01"],
    }


def _make_stage2_payload():
    now_s = int(time.time())
    return {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": 3,
            "lte_cells": [{"pci": 101, "rsrp": -84}],
        },
        "watchdog": {},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP-AP-01",
                "rssi": -48,
                "mhz": 2437,
                "last": now_s,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "LAB-5G",
                "rssi": -56,
                "mhz": 5180,
                "last": now_s,
            },
        ],
        "ring": ["ring_001.bin"],
        "mib": None,
        "paging": None,
        "phy": None,
        "ha_ts": None,
        "cells_n": 1,
        "gnss_n": 1,
    }


def _install_api_stubs(page):
    field_data = _make_field_payload()
    stage2_data = _make_stage2_payload()
    prov_data = {
        "fix_n": 42,
        "nofix_n": 0,
        "last_fix_ts": int(time.time()) - 5,
        "last_lat": 37.7749,
        "last_lon": -122.4194,
        "wifi_n": 128,
        "lte_n": 14,
        "evt_n": 6,
        "ring_n": 3,
    }
    ins_data = {
        "contacts": {
            "wifi:aa:bb:cc:dd:ee:01": {
                "label": "CORP-AP-01",
                "kind": "wifi",
                "close": -48,
                "last_ago": 3,
                "dwell_h": 2.0,
                "slope": 0.0,
                "mhz": 2437,
                "bssid": "aa:bb:cc:dd:ee:01",
            }
        }
    }

    now_s = int(time.time())
    hists_data = {
        "w:aa:bb:cc:dd:ee:01": [[now_s - 600 * (16 - i), -48 - (i % 3)] for i in range(16)],
        "w:aa:bb:cc:dd:ee:02": [[now_s - 600 * (16 - i), -56 - (i % 2)] for i in range(16)],
    }
    heat_data = {
        "t0": now_s - 21600,
        "ts": now_s,
        "bucket": 300,
        "chans": [1, 6, 11, 36],
        "grid": {
            "1": [1, 2, 0, 3, 2],
            "6": [4, 5, 3, 4, 6],
            "11": [1, 0, 2, 1, 1],
            "36": [2, 3, 2, 1, 2],
        },
    }
    lte_truth_data = {
        "sim": "ABSENT",
        "hours": 24,
        "bucket_count": 144,
        "window_start": now_s - 86400,
        "window_end": now_s,
        "mib": {"dl_bw": "10MHz", "phich": "normal"},
        "mib_ts": now_s - 30,
        "cells": [
            {
                "pci": 101,
                "earfcn": 5110,
                "n": 42,
                "active_buckets": 24,
                "first": now_s - 7200,
                "last": now_s - 10,
                "bucket_runs": [[110, 134]],
            }
        ],
    }

    def handle_route(route):
        url = route.request.url
        if "/api/field_prov" in url:
            body = json.dumps(prov_data)
        elif "/api/field" in url:
            body = json.dumps(field_data)
        elif "/api/stage2" in url:
            body = json.dumps(stage2_data)
        elif "/api/wifi" in url:
            body = json.dumps(stage2_data["wifi"])
        elif "/api/insights" in url:
            body = json.dumps(ins_data)
        elif "/api/hists" in url:
            body = json.dumps(hists_data)
        elif "/api/heat" in url:
            body = json.dumps(heat_data)
        elif "/api/lte_truth" in url:
            body = json.dumps(lte_truth_data)
        elif "/api/contact" in url:
            body = json.dumps(
                {
                    "key": "wifi:aa:bb:cc:dd:ee:01",
                    "facts": {
                        "ssid": "CORP-AP-01",
                        "bssid": "aa:bb:cc:dd:ee:01",
                        "mhz": 2437,
                        "chan": 6,
                        "rssi": -48,
                    },
                    "hist": [[int(time.time()) - 60, -48], [int(time.time()), -46]],
                    "watch": True,
                    "note": "",
                    "active_days_7d": 1,
                }
            )
        elif "/api/notes" in url or "/api/watch" in url or "/api/meta" in url:
            body = json.dumps({})
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)


class TestStaticConstraints(unittest.TestCase):
    def test_chrome56_css_and_es5_guardrails(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        style = html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertNotRegex(style, r"(?:^|[;{]\s*)gap\s*:")
        self.assertNotRegex(style, r"display\s*:\s*grid\b")
        self.assertNotRegex(style, r"aspect-ratio\s*:")
        self.assertNotIn("ResizeObserver", html)
        self.assertIn('<canvas id="field" width="1864" height="1010"></canvas>', html)
        self.assertIn("function syncBootLayout()", html)
        self.assertIn("function sizeCanvasToDisplay(canvas,maxDpr)", html)
        self.assertIn("orientationchange", html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestResponsiveBootAndField(unittest.TestCase):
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

    def _open_page(self, width, height, device_scale_factor=1):
        ctx = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=device_scale_factor,
        )
        page = ctx.new_page()
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_timeout(450)
        return ctx, page

    def test_boot_canvas_aspect_and_no_overlap_across_viewports(self):
        viewports = [
            (1920, 1200),
            (1920, 1080),
            (1280, 720),
            (1024, 768),
            (800, 1280),
        ]
        for vw, vh in viewports:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page = self._open_page(vw, vh)
                try:
                    m = page.evaluate(
                        """() => {
                        var cv = document.getElementById('bootCanvas');
                        var bz = document.getElementById('bootz');
                        var st = document.getElementById('bootStageRow');
                        var eb = document.getElementById('enterB');
                        var bzl = document.getElementById('bootBezel');
                        var cr = cv.getBoundingClientRect();
                        var sr = st.getBoundingClientRect();
                        var er = eb.getBoundingClientRect();
                        var br = bzl.getBoundingClientRect();
                        var g = window.__bootGeom;
                        return {
                            bw: cv.width, bh: cv.height,
                            cw: cr.width, ch: cr.height,
                            bzW: bz.clientWidth, bzH: bz.clientHeight,
                            stageBot: sr.bottom - cr.top,
                            enterBot: er.bottom - cr.top,
                            bezelTop: br.top - cr.top,
                            geom: g
                        };
                    }"""
                    )
                    self.assertLessEqual(m["bw"], 1920)
                    self.assertLessEqual(m["bh"], 1200)
                    self.assertLessEqual(m["bw"], m["bzW"])
                    self.assertLessEqual(m["bh"], m["bzH"])

                    buf_ar = m["bw"] / m["bh"]
                    css_ar = m["cw"] / m["ch"]
                    distortion_pct = abs(buf_ar - css_ar) / css_ar * 100.0
                    self.assertLess(
                        distortion_pct,
                        0.5,
                        f"Expected ~0% aspect distortion at {vw}x{vh}, got {distortion_pct:.3f}%",
                    )

                    g = m["geom"]
                    self.assertGreaterEqual(
                        g["pTop"],
                        m["stageBot"],
                        f"Plot top {g['pTop']} overlaps #bootStageRow bottom {m['stageBot']}",
                    )
                    self.assertGreaterEqual(
                        g["pTop"],
                        m["enterBot"],
                        f"Plot top {g['pTop']} overlaps #enterB bottom {m['enterBot']}",
                    )
                    self.assertLessEqual(
                        g["pBot"],
                        m["bezelTop"],
                        f"Plot bottom {g['pBot']} overlaps #bootBezel top {m['bezelTop']}",
                    )
                    self.assertGreaterEqual(
                        g["pBot"] - g["pTop"],
                        100,
                        f"Plot band too short at {vw}x{vh}: {g['pBot'] - g['pTop']}px",
                    )
                finally:
                    ctx.close()

    def test_boot_canvas_updates_cleanly_on_resize(self):
        ctx, page = self._open_page(1920, 1080)
        try:
            page.set_viewport_size({"width": 1024, "height": 768})
            page.wait_for_timeout(250)
            m = page.evaluate(
                """() => {
                var cv = document.getElementById('bootCanvas');
                var cr = cv.getBoundingClientRect();
                var sr = document.getElementById('bootStageRow').getBoundingClientRect();
                var br = document.getElementById('bootBezel').getBoundingClientRect();
                return {
                    bw: cv.width, bh: cv.height,
                    cw: cr.width, ch: cr.height,
                    stageBot: sr.bottom - cr.top,
                    bezelTop: br.top - cr.top,
                    geom: window.__bootGeom
                };
            }"""
            )
            self.assertEqual(m["bw"], 1024)
            self.assertEqual(m["bh"], 768)
            self.assertGreaterEqual(m["geom"]["pTop"], m["stageBot"])
            self.assertLessEqual(m["geom"]["pBot"], m["bezelTop"])
        finally:
            ctx.close()

    def test_exit_morph_aligns_with_hud_scope_on_desktop(self):
        for vw, vh in [(1920, 1080), (1280, 720)]:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page = self._open_page(vw, vh)
                try:
                    page.locator("#enterB").click()
                    page.wait_for_timeout(80)
                    m = page.evaluate(
                        """() => {
                        var sc = document.getElementById('hudScopeC').getBoundingClientRect();
                        var tabs = document.getElementById('tabs').getBoundingClientRect();
                        var g = window.__bootGeom;
                        return {
                            scLeft: sc.left, scRight: sc.right, scTop: sc.top, scBot: sc.bottom,
                            tabsRight: tabs.right,
                            hudL: g.hudL, hudR: g.hudR, hudTop: g.hudTop, hudBot: g.hudBot
                        };
                    }"""
                    )
                    self.assertLessEqual(abs(m["hudL"] - m["scLeft"]), 2.0)
                    self.assertLessEqual(abs(m["hudR"] - m["scRight"]), 2.0)
                    self.assertLessEqual(abs(m["hudBot"] - m["scBot"]), 2.0)
                    self.assertGreaterEqual(
                        m["hudL"],
                        m["tabsRight"],
                        "Exit morph spilled horizontally into #tabs",
                    )
                finally:
                    ctx.close()

    def test_field_view_flex_fit_no_clipping_and_hit_testing(self):
        for vw, vh in [(1920, 1200), (1920, 1080)]:
            for tmrail_on in (False, True):
                with self.subTest(viewport=f"{vw}x{vh}", tmrail=tmrail_on):
                    ctx, page = self._open_page(vw, vh)
                    try:
                        page.locator("#enterB").click()
                        page.wait_for_timeout(520)
                        if tmrail_on:
                            page.evaluate("document.getElementById('tmrail').style.display='flex';")
                        page.evaluate("setView('field');")
                        page.wait_for_timeout(350)

                        m = page.evaluate(
                            """() => {
                            var vf = document.getElementById('v-field');
                            var fc = document.getElementById('field');
                            var vfr = vf.getBoundingClientRect();
                            var fcr = fc.getBoundingClientRect();
                            return {
                                vfTop: vfr.top, vfBot: vfr.bottom, vfLeft: vfr.left, vfRight: vfr.right,
                                fcTop: fcr.top, fcBot: fcr.bottom, fcLeft: fcr.left, fcRight: fcr.right,
                                fcW: fcr.width, fcH: fcr.height,
                                bw: fc.width, bh: fc.height,
                                FW: FW, FH: FH
                            };
                        }"""
                        )
                        self.assertEqual(m["bw"], m["FW"])
                        self.assertEqual(m["bh"], m["FH"])
                        self.assertAlmostEqual(m["fcW"], m["bw"], delta=1.0)
                        self.assertAlmostEqual(m["fcH"], m["bh"], delta=1.0)
                        self.assertLessEqual(
                            m["fcBot"],
                            m["vfBot"] + 1.0,
                            f"#field bottom {m['fcBot']} exceeds #v-field bottom {m['vfBot']}",
                        )
                        self.assertLessEqual(
                            m["fcRight"],
                            m["vfRight"] + 1.0,
                            f"#field right {m['fcRight']} exceeds #v-field right {m['vfRight']}",
                        )

                        # Click the emitter streak at 2437 MHz near the top (recent time)
                        pt = page.evaluate(
                            """() => {
                            var fc = document.getElementById('field');
                            var r = fc.getBoundingClientRect();
                            var px = fX(2437);
                            var py = fY(F.mins - 10);
                            return {
                                x: r.left + (px / FW) * r.width,
                                y: r.top + (py / FH) * r.height
                            };
                        }"""
                        )
                        page.mouse.click(pt["x"], pt["y"])
                        page.wait_for_timeout(250)
                        drawer_open = page.evaluate(
                            "window.getComputedStyle(document.getElementById('drawer')).display === 'block'"
                        )
                        drawer_title = page.evaluate(
                            "document.getElementById('dwT').textContent"
                        )
                        self.assertTrue(drawer_open, "Clicking scaled #field streak did not open drawer")
                        self.assertIn("CORP-AP-01", drawer_title)
                    finally:
                        ctx.close()

    def test_field_view_resizes_when_provenance_grows(self):
        ctx, page = self._open_page(1920, 1080)
        try:
            page.locator("#enterB").click()
            page.wait_for_timeout(520)
            page.evaluate(
                """() => {
                document.getElementById('tmrail').style.display = 'flex';
                setView('field');
            }"""
            )
            page.wait_for_timeout(300)
            before_h = page.evaluate(
                "document.getElementById('field').getBoundingClientRect().height"
            )
            page.evaluate(
                """() => {
                var p = document.getElementById('fpProv');
                p.innerHTML = '<div style="height:400px">LARGE PROVENANCE BLOCK</div>';
                if (typeof syncFieldSize === 'function') syncFieldSize();
            }"""
            )
            page.wait_for_timeout(100)
            m = page.evaluate(
                """() => {
                var vf = document.getElementById('v-field');
                var fc = document.getElementById('field');
                var vfr = vf.getBoundingClientRect();
                var fcr = fc.getBoundingClientRect();
                return {
                    vfBot: vfr.bottom,
                    fcBot: fcr.bottom,
                    fcH: fcr.height,
                    bh: fc.height,
                    FH: FH
                };
            }"""
            )
            self.assertLess(m["fcH"], before_h)
            self.assertGreater(m["fcH"], 100)
            self.assertEqual(m["bh"], m["FH"])
            self.assertAlmostEqual(m["fcH"], m["bh"], delta=1.0)
            self.assertLessEqual(m["fcBot"], m["vfBot"] + 1.0)
        finally:
            ctx.close()

    def test_all_14_canvases_scale_to_display_and_capped_dpr(self):
        cases = [
            (1280, 800, 2, 2),
            (390, 844, 2, 2),
            (390, 844, 3, 2),
        ]
        view_sequence = [
            ("hud", ("hudScopeC", "tlc", "opCanvas", "spk")),
            ("wifi", ("heatC",)),
            ("lte", ("phyBig", "lteC")),
            ("fx", ("wf", "heat")),
            ("field", ("field",)),
            ("graph", ("graphC", "sigC")),
        ]
        for vw, vh, dpr, expected_dpr in cases:
            with self.subTest(viewport=f"{vw}x{vh}", dpr=dpr):
                ctx, page = self._open_page(vw, vh, device_scale_factor=dpr)
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                try:
                    # 1. Measure #bootCanvas while splash is active
                    boot_m = page.evaluate(
                        """() => {
                        var cv = document.getElementById('bootCanvas');
                        return {
                            bw: cv.width, bh: cv.height,
                            cw: cv.clientWidth, ch: cv.clientHeight
                        };
                    }"""
                    )
                    self.assertGreater(boot_m["cw"], 0)
                    self.assertGreater(boot_m["ch"], 0)
                    self.assertAlmostEqual(
                        boot_m["bw"], round(boot_m["cw"] * expected_dpr), delta=1
                    )
                    self.assertAlmostEqual(
                        boot_m["bh"], round(boot_m["ch"] * expected_dpr), delta=1
                    )

                    # Dismiss boot splash
                    page.locator("#enterB").click()
                    page.wait_for_timeout(520)

                    measured = {"bootCanvas": boot_m}

                    # 2. Measure every canvas across all views
                    for view_name, canvas_ids in view_sequence:
                        page.evaluate(f"setView('{view_name}');")
                        page.wait_for_timeout(220)
                        res = page.evaluate(
                            """(ids) => {
                            var out = {};
                            for (var i = 0; i < ids.length; i++) {
                                var id = ids[i];
                                var c = document.getElementById(id);
                                var x = c.getContext('2d');
                                var tr = x && x.getTransform ? x.getTransform() : {a: 1, d: 1};
                                var fontPx = 0;
                                var fm = String(x.font || '').match(/(\\d+(?:\\.\\d+)?)px/);
                                if (fm) fontPx = parseFloat(fm[1]);
                                out[id] = {
                                    bw: c.width, bh: c.height,
                                    cw: c.clientWidth, ch: c.clientHeight,
                                    tx: tr.a, ty: tr.d,
                                    fontPx: fontPx
                                };
                            }
                            return out;
                        }""",
                            list(canvas_ids),
                        )
                        for cid, m in res.items():
                            measured[cid] = m
                            self.assertGreater(m["cw"], 0, f"{cid} clientWidth == 0")
                            self.assertGreater(m["ch"], 0, f"{cid} clientHeight == 0")
                            self.assertAlmostEqual(
                                m["bw"],
                                round(m["cw"] * expected_dpr),
                                delta=1,
                                msg=f"{cid} width mismatch at {vw}x{vh} dpr={dpr}: {m}",
                            )
                            self.assertAlmostEqual(
                                m["bh"],
                                round(m["ch"] * expected_dpr),
                                delta=1,
                                msg=f"{cid} height mismatch at {vw}x{vh} dpr={dpr}: {m}",
                            )
                            self.assertAlmostEqual(
                                m["tx"],
                                expected_dpr,
                                delta=0.05,
                                msg=f"{cid} transform scaleX mismatch: {m}",
                            )
                            # Effective CSS font size = fontPx * (cw * tx / bw) === fontPx
                            if m["fontPx"] > 0:
                                css_font_px = m["fontPx"] * (m["cw"] * m["tx"] / m["bw"])
                                self.assertGreaterEqual(
                                    css_font_px,
                                    7.5,
                                    f"{cid} CSS label font shrunk below readable size: {css_font_px}",
                                )

                    # 3. Open contact drawer and verify #dwC
                    page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
                    page.wait_for_timeout(220)
                    dw_m = page.evaluate(
                        """() => {
                        var c = document.getElementById('dwC');
                        var x = c.getContext('2d');
                        var tr = x && x.getTransform ? x.getTransform() : {a: 1, d: 1};
                        return {
                            bw: c.width, bh: c.height,
                            cw: c.clientWidth, ch: c.clientHeight,
                            tx: tr.a, ty: tr.d
                        };
                    }"""
                    )
                    measured["dwC"] = dw_m
                    self.assertGreater(dw_m["cw"], 0)
                    self.assertGreater(dw_m["ch"], 0)
                    self.assertAlmostEqual(
                        dw_m["bw"], round(dw_m["cw"] * expected_dpr), delta=1
                    )
                    self.assertAlmostEqual(
                        dw_m["bh"], round(dw_m["ch"] * expected_dpr), delta=1
                    )
                    self.assertAlmostEqual(dw_m["tx"], expected_dpr, delta=0.05)

                    # Confirm all 14 DOM canvases were verified
                    self.assertEqual(len(measured), 14)

                    # 4. Verify pointer hit testing at 2x DPR on #field, #graphC, and #hudScopeC
                    if dpr == 2 and vw == 1280:
                        page.evaluate("closeDrawer(); setView('field');")
                        page.wait_for_timeout(250)
                        f_pt = page.evaluate(
                            """() => {
                            var fc = document.getElementById('field');
                            var r = fc.getBoundingClientRect();
                            return {
                                x: r.left + (fX(2437) / FW) * r.width,
                                y: r.top + (fY(F.mins - 10) / FH) * r.height
                            };
                        }"""
                        )
                        page.mouse.click(f_pt["x"], f_pt["y"])
                        page.wait_for_timeout(200)
                        self.assertEqual(
                            page.evaluate("document.getElementById('drawer').style.display"),
                            "block",
                            "Clicking #field emitter at 2x DPR did not open drawer",
                        )

                        page.evaluate("closeDrawer(); setView('graph');")
                        page.wait_for_timeout(220)
                        g_pt = page.evaluate(
                            """() => {
                            var gc = document.getElementById('graphC');
                            var r = gc.getBoundingClientRect();
                            var n = GN && GN.nodes && GN.nodes[0];
                            return n ? {x: r.left + n.x, y: r.top + n.y} : null;
                        }"""
                        )
                        self.assertIsNotNone(g_pt, "Expected at least one graph node")
                        page.mouse.click(g_pt["x"], g_pt["y"])
                        page.wait_for_timeout(200)
                        self.assertEqual(
                            page.evaluate("document.getElementById('drawer').style.display"),
                            "block",
                            "Clicking #graphC node at 2x DPR did not open drawer",
                        )

                        page.evaluate("closeDrawer(); setView('hud');")
                        page.wait_for_timeout(220)
                        h_pt = page.evaluate(
                            """() => {
                            var sc = document.getElementById('hudScopeC');
                            var r = sc.getBoundingClientRect();
                            var pk = HUD_PEAKS && HUD_PEAKS[0];
                            return pk ? {x: r.left + pk.x, y: r.top + r.height * 0.5} : null;
                        }"""
                        )
                        self.assertIsNotNone(h_pt, "Expected at least one HUD peak")
                        page.mouse.move(h_pt["x"], h_pt["y"])
                        page.wait_for_timeout(80)
                        self.assertIsNotNone(
                            page.evaluate("HUD_HOVER"),
                            "Hovering #hudScopeC peak at 2x DPR did not set HUD_HOVER",
                        )

                    self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
