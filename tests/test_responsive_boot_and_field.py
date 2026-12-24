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
            body = json.dumps({"wifi:aa:bb:cc:dd:ee:01": [[int(time.time()) - 60, -48]]})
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

    def _open_page(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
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
                    pre_bg = page.evaluate(
                        """() => {
                        var bz = document.getElementById('bootz');
                        var bg = bz ? getComputedStyle(bz).backgroundColor : null;
                        window.__bootMorphFade = {samples: [], minAlpha: null};
                        function parseAlpha(col) {
                            var match = col && col.match(/^rgba?\\(\\s*\\d+\\s*,\\s*\\d+\\s*,\\s*\\d+(?:\\s*,\\s*([0-9.]+))?\\s*\\)$/);
                            if (!match) return null;
                            return match[1] === undefined ? 1.0 : parseFloat(match[1]);
                        }
                        function sample() {
                            var el = document.getElementById('bootz');
                            if (!el || !el.parentNode) return;
                            if (el.classList.contains('morph')) {
                                var a = parseAlpha(getComputedStyle(el).backgroundColor);
                                if (a !== null) {
                                    window.__bootMorphFade.samples.push(a);
                                    if (window.__bootMorphFade.minAlpha === null || a < window.__bootMorphFade.minAlpha) {
                                        window.__bootMorphFade.minAlpha = a;
                                    }
                                }
                            }
                            requestAnimationFrame(sample);
                        }
                        requestAnimationFrame(sample);
                        return bg;
                    }"""
                    )
                    self.assertEqual(
                        pre_bg,
                        "rgb(0, 0, 0)",
                        "Pre-morph #bootz background should remain solid black",
                    )
                    page.locator("#enterB").click()
                    page.wait_for_timeout(80)
                    m = page.evaluate(
                        """() => {
                        var sc = document.getElementById('hudScopeC').getBoundingClientRect();
                        var cv = document.getElementById('bootCanvas');
                        var cvRect = cv ? cv.getBoundingClientRect() : {left: 0, top: 0};
                        var tabs = document.getElementById('tabs').getBoundingClientRect();
                        var g = window.__bootGeom;
                        var hp = HUD_SCOPE_PLOT;
                        var boxL = sc.left - cvRect.left;
                        var boxTop = sc.top - cvRect.top;
                        return {
                            expL: boxL + sc.width * (hp.pL / hp.W),
                            expR: boxL + sc.width * (hp.pR / hp.W),
                            expBaseNear: boxTop + sc.height * (hp.baseNear / hp.H),
                            expBaseFar: boxTop + sc.height * (hp.baseFar / hp.H),
                            expPeakH: sc.height * (hp.peakH / hp.H),
                            expPIn: sc.width * (hp.pIn / hp.W),
                            tabsRight: tabs.right,
                            hudL: g.hudL, hudR: g.hudR, hudTop: g.hudTop, hudBot: g.hudBot,
                            hudBaseNear: g.hudBaseNear, hudBaseFar: g.hudBaseFar,
                            hudPeakH: g.hudPeakH, hudPIn: g.hudPIn
                        };
                    }"""
                    )
                    self.assertLessEqual(abs(m["hudL"] - m["expL"]), 2.0)
                    self.assertLessEqual(abs(m["hudR"] - m["expR"]), 2.0)
                    self.assertLessEqual(abs(m["hudBaseNear"] - m["expBaseNear"]), 2.0)
                    self.assertLessEqual(abs(m["hudBot"] - m["expBaseNear"]), 2.0)
                    self.assertLessEqual(abs(m["hudBaseFar"] - m["expBaseFar"]), 2.0)
                    self.assertLessEqual(abs(m["hudPeakH"] - m["expPeakH"]), 2.0)
                    self.assertLessEqual(abs(m["hudPIn"] - m["expPIn"]), 2.0)
                    self.assertGreater(
                        m["hudBaseNear"],
                        m["hudBaseFar"],
                        "Exit morph collapsed 2.5D perspective baselines",
                    )
                    self.assertGreaterEqual(
                        m["hudL"],
                        m["tabsRight"],
                        "Exit morph spilled horizontally into #tabs",
                    )
                    page.wait_for_function("() => !document.getElementById('bootz')", timeout=2000)
                    fade = page.evaluate("() => window.__bootMorphFade")
                    self.assertTrue(
                        fade["samples"],
                        "Expected #bootz.morph background alpha samples before removal",
                    )
                    self.assertIsNotNone(fade["minAlpha"])
                    self.assertGreaterEqual(fade["minAlpha"], 0.0)
                    self.assertLess(
                        fade["minAlpha"],
                        1.0,
                        f"Expected #bootz background alpha to fade below 1.0 during morph tail, got {fade}",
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


if __name__ == "__main__":
    unittest.main()
