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
        self.assertRegex(
            html,
            r'<canvas\b[^>]*\bid="field"[^>]*\bwidth="1864"[^>]*\bheight="1010"[^>]*>.*?</canvas>',
        )
        self.assertIn("function syncBootLayout()", html)
        self.assertIn("function sizeCanvasToDisplay(", html)
        self.assertIn("orientationchange", html)
        self.assertIn('addEventListener("orientationchange",onFieldResize);', html)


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
            (1440, 900),
            (1280, 800),
            (1280, 720),
            (1024, 768),
            (1024, 600),
            (960, 600),
            (800, 1280),
            (360, 640),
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
                        var op = document.getElementById('bootOpStage');
                        var slot = document.getElementById('bootPlotSlot');
                        var title = document.querySelector('#bootHero .brand-title');
                        var eb = document.getElementById('enterB');
                        var bzl = document.getElementById('bootBezel');
                        var cr = cv.getBoundingClientRect();
                        var sr = st.getBoundingClientRect();
                        var er = eb.getBoundingClientRect();
                        var br = bzl.getBoundingClientRect();
                        var slotVis = !!(slot && slot.offsetHeight > 0);
                        var slr = slotVis ? slot.getBoundingClientRect() : null;
                        var opVis = !!(op && op.offsetWidth > 0 && op.offsetHeight > 0);
                        var opr = opVis ? op.getBoundingClientRect() : null;
                        var tr = title ? title.getBoundingClientRect() : null;
                        var g = window.__bootGeom;
                        return {
                            bw: cv.width, bh: cv.height,
                            cw: cr.width, ch: cr.height,
                            bzW: bz.clientWidth, bzH: bz.clientHeight,
                            stageBot: sr.bottom - cr.top,
                            enterBot: er.bottom - cr.top,
                            bezelTop: br.top - cr.top,
                            slotVisible: slotVis,
                            slotTop: slr ? (slr.top - cr.top) : null,
                            slotBot: slr ? (slr.bottom - cr.top) : null,
                            opVisible: opVis,
                            opLeft: opr ? opr.left : null,
                            opBot: opr ? (opr.bottom - cr.top) : null,
                            titleRight: tr ? tr.right : null,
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
                    if vw >= 1280:
                        self.assertTrue(
                            m["opVisible"],
                            f"Expected #bootOpStage to stay visible at {vw}x{vh}",
                        )
                        self.assertFalse(
                            m["slotVisible"],
                            f"Expected #bootPlotSlot to stay hidden on desktop at {vw}x{vh}",
                        )
                    else:
                        self.assertFalse(
                            m["opVisible"],
                            f"Expected #bootOpStage to stay hidden at {vw}x{vh}",
                        )
                        self.assertTrue(
                            m["slotVisible"],
                            f"Expected #bootPlotSlot to be visible at {vw}x{vh}",
                        )
                        self.assertGreaterEqual(
                            g["pTop"],
                            m["slotTop"] - 0.5,
                            f"Plot top {g['pTop']} above #bootPlotSlot top {m['slotTop']} at {vw}x{vh}",
                        )
                        self.assertLessEqual(
                            g["pBot"],
                            m["slotBot"] + 0.5,
                            f"Plot bottom {g['pBot']} below #bootPlotSlot bottom {m['slotBot']} at {vw}x{vh}",
                        )
                    if m["opVisible"]:
                        self.assertLess(
                            m["titleRight"],
                            m["opLeft"],
                            f"#bootHero .brand-title right {m['titleRight']} overlaps #bootOpStage left {m['opLeft']} at {vw}x{vh}",
                        )
                        self.assertGreaterEqual(
                            g["pTop"],
                            m["opBot"],
                            f"Plot top {g['pTop']} overlaps #bootOpStage bottom {m['opBot']} at {vw}x{vh}",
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

    def test_boot_bezel_and_msg_above_fold_on_compact_viewports(self):
        for vw, vh in [(960, 600), (1024, 600), (360, 640)]:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page = self._open_page(vw, vh)
                try:
                    # Wait for bootSnapIn entrance transitions (0.36s delay + 0.38s dur) to settle
                    page.wait_for_timeout(500)
                    m = page.evaluate(
                        """() => {
                        var bz = document.getElementById('bootz');
                        var bzl = document.getElementById('bootBezel');
                        var msg = document.getElementById('bootMsg');
                        var bays = document.querySelectorAll('#bootMods .bb-bay');
                        var br = bzl.getBoundingClientRect();
                        var mr = msg.getBoundingClientRect();
                        var hiddenPx = Math.max(0, br.bottom - window.innerHeight);
                        var hiddenPct = br.height > 0 ? (hiddenPx / br.height) * 100.0 : 0.0;
                        var bayRects = [];
                        for (var i = 0; i < bays.length; i++) {
                            var r = bays[i].getBoundingClientRect();
                            bayRects.push({ top: r.top, bottom: r.bottom, height: r.height });
                        }
                        var g = window.__bootGeom;
                        return {
                            innerH: window.innerHeight,
                            scrollH: bz.scrollHeight,
                            clientH: bz.clientHeight,
                            overflowY: bz.scrollHeight - bz.clientHeight,
                            bezelTop: br.top,
                            bezelBot: br.bottom,
                            bezelH: br.height,
                            hiddenPct: hiddenPct,
                            msgTop: mr.top,
                            msgBot: mr.bottom,
                            bayCount: bays.length,
                            bayRects: bayRects,
                            plotH: g ? (g.pBot - g.pTop) : 0
                        };
                    }"""
                    )
                    self.assertLessEqual(
                        m["overflowY"],
                        0,
                        f"Expected 0px vertical overflow on #bootz at {vw}x{vh}, got {m['overflowY']}px (scrollH={m['scrollH']}, clientH={m['clientH']})",
                    )
                    self.assertEqual(
                        m["hiddenPct"],
                        0.0,
                        f"Expected 0% of #bootBezel below fold at {vw}x{vh}, got {m['hiddenPct']:.1f}% (bottom={m['bezelBot']}, innerH={m['innerH']})",
                    )
                    self.assertGreaterEqual(m["msgTop"], 0.0)
                    self.assertLessEqual(
                        m["msgBot"],
                        m["innerH"] + 0.5,
                        f"#bootMsg bottom {m['msgBot']} exceeds viewport height {m['innerH']} at {vw}x{vh}",
                    )
                    self.assertEqual(m["bayCount"], 6)
                    for idx, br in enumerate(m["bayRects"]):
                        self.assertLessEqual(
                            br["bottom"],
                            m["innerH"] + 0.5,
                            f"Bay {idx} bottom {br['bottom']} exceeds viewport height {m['innerH']} at {vw}x{vh}",
                        )
                    if vw == 960 and vh == 600:
                        self.assertLess(
                            m["bezelH"],
                            90.0,
                            f"Expected #bootBezel height < 90px on 960x600 TB-X704V, got {m['bezelH']:.1f}px",
                        )
                    self.assertGreaterEqual(
                        m["plotH"],
                        100,
                        f"Expected plot band >= 100px at {vw}x{vh}, got {m['plotH']}px",
                    )
                finally:
                    ctx.close()

    def test_boot_canvas_fixed_coverage_when_scrolled_at_200pct_text_scale(self):
        # 1) 200% text scale (32px root) on 960x600: verify fixed canvas top=0, bottom=600, 0px uncovered
        ctx, page = self._open_page(960, 600)
        try:
            page.evaluate(
                """() => {
                document.documentElement.style.fontSize = '32px';
                window.dispatchEvent(new Event('resize'));
            }"""
            )
            page.wait_for_timeout(150)
            m = page.evaluate(
                """() => {
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                bz.scrollTop = bz.scrollHeight;
                var cr = cv.getBoundingClientRect();
                var cs = window.getComputedStyle(cv);
                return {
                    position: cs.position,
                    scrollTop: bz.scrollTop,
                    scrollHeight: bz.scrollHeight,
                    clientHeight: bz.clientHeight,
                    cvTop: cr.top,
                    cvBottom: cr.bottom,
                    uncoveredBottom: Math.max(0, window.innerHeight - cr.bottom)
                };
            }"""
            )
            self.assertEqual(m["position"], "fixed")
            self.assertAlmostEqual(m["cvTop"], 0.0, delta=0.5)
            self.assertAlmostEqual(m["cvBottom"], 600.0, delta=0.5)
            self.assertEqual(
                m["uncoveredBottom"],
                0.0,
                f"Expected 0px uncovered bottom strip at 200% scale on 960x600, got {m['uncoveredBottom']}px",
            )
            # If compact chrome still fits 960x600 at 32px, increase scale to force active scrollTop > 0
            if m["scrollTop"] == 0:
                m_scrolled = page.evaluate(
                    """() => {
                    document.documentElement.style.fontSize = '48px';
                    var bz = document.getElementById('bootz');
                    var cv = document.getElementById('bootCanvas');
                    bz.scrollTop = bz.scrollHeight;
                    var cr = cv.getBoundingClientRect();
                    return {
                        scrollTop: bz.scrollTop,
                        cvTop: cr.top,
                        cvBottom: cr.bottom,
                        uncoveredBottom: Math.max(0, window.innerHeight - cr.bottom)
                    };
                }"""
                )
                self.assertGreater(m_scrolled["scrollTop"], 0)
                self.assertAlmostEqual(m_scrolled["cvTop"], 0.0, delta=0.5)
                self.assertAlmostEqual(m_scrolled["cvBottom"], 600.0, delta=0.5)
                self.assertEqual(m_scrolled["uncoveredBottom"], 0.0)
        finally:
            ctx.close()

        # 2) 200% text scale (32px root) on 360x640: naturally overflows and scrolls
        ctx, page = self._open_page(360, 640)
        try:
            page.evaluate(
                """() => {
                document.documentElement.style.fontSize = '32px';
                var bz = document.getElementById('bootz');
                bz.scrollTop = bz.scrollHeight;
            }"""
            )
            page.wait_for_timeout(150)
            m = page.evaluate(
                """() => {
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                var cr = cv.getBoundingClientRect();
                return {
                    scrollTop: bz.scrollTop,
                    cvTop: cr.top,
                    cvBottom: cr.bottom,
                    uncoveredBottom: Math.max(0, window.innerHeight - cr.bottom)
                };
            }"""
            )
            self.assertGreater(m["scrollTop"], 0)
            self.assertAlmostEqual(m["cvTop"], 0.0, delta=0.5)
            self.assertAlmostEqual(m["cvBottom"], 640.0, delta=0.5)
            self.assertEqual(m["uncoveredBottom"], 0.0)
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

    def test_field_portrait_aspect_ratio_preserved_on_rotation_dpr2(self):
        # 1) Measure fresh 800x1280 portrait at DPR 2 (Lenovo Tab 4 10 Plus)
        fresh_ctx = self.browser.new_context(
            viewport={"width": 800, "height": 1280},
            device_scale_factor=2,
        )
        try:
            fresh_page = fresh_ctx.new_page()
            _install_api_stubs(fresh_page)
            fresh_page.goto(self.base_url, wait_until="domcontentloaded")
            fresh_page.wait_for_timeout(450)
            fresh_page.locator("#enterB").click()
            fresh_page.wait_for_timeout(520)
            fresh_page.evaluate("setView('field');")
            fresh_page.wait_for_timeout(350)
            fresh = fresh_page.evaluate(
                """() => {
                var fc = document.getElementById('field');
                var r = fc.getBoundingClientRect();
                return {
                    cssW: r.width,
                    cssH: r.height,
                    bw: fc.width,
                    bh: fc.height,
                    FW: FW,
                    FH: FH
                };
            }"""
            )
        finally:
            fresh_ctx.close()

        self.assertEqual(fresh["bw"], fresh["FW"] * 2)
        self.assertEqual(fresh["bh"], fresh["FH"] * 2)
        self.assertAlmostEqual(fresh["cssW"], fresh["FW"], delta=1.0)
        self.assertAlmostEqual(fresh["cssH"], fresh["FH"], delta=1.0)
        expected_h = max(1, round(fresh["FW"] * (1010.0 / 1864.0)))
        self.assertEqual(fresh["FH"], expected_h)

        # 2) Start in 1280x800 landscape at DPR 2, enter field view, then rotate to 800x1280
        ctx = self.browser.new_context(
            viewport={"width": 1280, "height": 800},
            device_scale_factor=2,
        )
        try:
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            _install_api_stubs(page)
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_timeout(450)
            page.locator("#enterB").click()
            page.wait_for_timeout(520)
            page.evaluate("setView('field');")
            page.wait_for_timeout(350)

            landscape = page.evaluate(
                """() => {
                var fc = document.getElementById('field');
                var r = fc.getBoundingClientRect();
                return { cssW: r.width, cssH: r.height, bw: fc.width, bh: fc.height };
            }"""
            )
            self.assertGreater(landscape["bw"], fresh["bw"])

            # Rotate from landscape (1280x800) to portrait (800x1280)
            page.set_viewport_size({"width": 800, "height": 1280})
            page.wait_for_timeout(350)

            rotated = page.evaluate(
                """() => {
                var fc = document.getElementById('field');
                var r = fc.getBoundingClientRect();
                return {
                    cssW: r.width,
                    cssH: r.height,
                    bw: fc.width,
                    bh: fc.height,
                    FW: FW,
                    FH: FH
                };
            }"""
            )
            self.assertEqual(rotated["bw"], rotated["FW"] * 2)
            self.assertEqual(rotated["bh"], rotated["FH"] * 2)
            self.assertEqual(
                rotated["FW"],
                fresh["FW"],
                f"Expected rotated portrait logical width {fresh['FW']}, got {rotated['FW']}",
            )
            self.assertEqual(
                rotated["FH"],
                fresh["FH"],
                f"Expected rotated portrait logical height {fresh['FH']} (no shrinkage), got {rotated['FH']}",
            )
            self.assertEqual(
                rotated["bw"],
                fresh["bw"],
                f"Expected rotated portrait backing width {fresh['bw']}, got {rotated['bw']}",
            )
            self.assertEqual(
                rotated["bh"],
                fresh["bh"],
                f"Expected rotated portrait backing height {fresh['bh']} (no shrinkage), got {rotated['bh']}",
            )
            self.assertAlmostEqual(rotated["cssW"], fresh["cssW"], delta=1.0)
            self.assertAlmostEqual(rotated["cssH"], fresh["cssH"], delta=1.0)

            # Verify click hit-testing remains accurate after rotation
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
            self.assertTrue(drawer_open, "Clicking rotated #field streak did not open drawer")
            self.assertIn("CORP-AP-01", drawer_title)

            # Verify dispatching orientationchange triggers syncFieldSize via onFieldResize
            page.evaluate(
                """() => {
                window.__syncFieldCalls = 0;
                var origSync = syncFieldSize;
                syncFieldSize = function() {
                    window.__syncFieldCalls++;
                    return origSync.apply(this, arguments);
                };
                window.dispatchEvent(new Event('orientationchange'));
            }"""
            )
            page.wait_for_timeout(250)
            sync_calls = page.evaluate("window.__syncFieldCalls")
            self.assertGreaterEqual(
                sync_calls,
                1,
                f"Expected orientationchange to invoke syncFieldSize, got {sync_calls} calls",
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_boot_callout_no_overlap_and_axis_tick_clearance_at_1280x800(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.add_init_script(
            """
            (function() {
                window.__bootCurFrame = { boxes: [], texts: [] };
                window.__bootLastFrame = { boxes: [], texts: [] };
                var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                CanvasRenderingContext2D.prototype.clearRect = function() {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        if (window.__bootCurFrame.boxes.length || window.__bootCurFrame.texts.length) {
                            window.__bootLastFrame = window.__bootCurFrame;
                        }
                        window.__bootCurFrame = { boxes: [], texts: [] };
                    }
                    return origClearRect.apply(this, arguments);
                };
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && this.fillStyle === '#0a101d' && w === 136 && (h === 28 || h === 18)) {
                        window.__bootCurFrame.boxes.push({ x: x, y: y, w: w, h: h });
                    }
                    return origFillRect.apply(this, arguments);
                };
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        var s = String(text);
                        var w = this.measureText(s).width;
                        var align = this.textAlign || 'start';
                        var left = align === 'right' ? (x - w) : (align === 'center' ? (x - w / 2) : x);
                        window.__bootCurFrame.texts.push({
                            text: s,
                            x: x,
                            y: y,
                            textAlign: align,
                            width: w,
                            left: left,
                            right: left + w
                        });
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )
        try:
            page.goto(self.base_url, wait_until="load")
            page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
            # Wait past initial acquisition sweep (1.48s) so all bins are armed
            page.wait_for_timeout(1700)
            # Pause fallback /api/stage2 polling so it does not overwrite our bootFeed payload
            page.route("**/api/stage2**", lambda route: route.abort())
            now_s = int(time.time())
            page.evaluate(
                """(payload) => {
                    window.bootFeed(payload);
                }""",
                {
                    "state": {
                        "wifi": "LIVE",
                        "lte": "STANDBY",
                        "ble": "STANDBY",
                        "gnss": "LIVE",
                        "rtl_sdr": "STANDBY",
                        "sdcard": "LIVE",
                        "wifi_networks": 3,
                        "lte_cells": [],
                    },
                    "wifi": [
                        {
                            "bssid": "aa:bb:cc:dd:ee:11",
                            "ssid": "Strong5G_Mid",
                            "rssi": -22,
                            "mhz": 5500,
                            "last": now_s,
                        },
                        {
                            "bssid": "aa:bb:cc:dd:ee:12",
                            "ssid": "Strong5G_Top",
                            "rssi": -24,
                            "mhz": 5885,
                            "last": now_s,
                        },
                        {
                            "bssid": "aa:bb:cc:dd:ee:13",
                            "ssid": "Strong24G_Ref",
                            "rssi": -30,
                            "mhz": 2437,
                            "last": now_s,
                        },
                    ],
                    "ring": ["ring_001.bin"],
                },
            )
            # Let spring physics settle and multiple frames paint
            page.wait_for_timeout(450)
            snap = page.evaluate(
                """() => ({
                    geom: window.__bootGeom,
                    frame: window.__bootLastFrame
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            geom = snap["geom"]
            frame = snap["frame"]
            boxes = frame["boxes"]
            texts = frame["texts"]
            text_values = [t["text"] for t in texts]

            self.assertEqual(geom["pL"], 72)
            self.assertIn("Strong5G_Mid", text_values)
            self.assertIn("Strong24G_Ref", text_values)
            self.assertNotIn(
                "Strong5G_Top",
                text_values,
                "Flipped Strong5G_Top callout should be suppressed to prevent collision with Strong5G_Mid",
            )
            self.assertGreaterEqual(len(boxes), 2)

            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    a, b = boxes[i], boxes[j]
                    horiz_overlap = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
                    self.assertLessEqual(
                        horiz_overlap,
                        -12.0 + 1e-6,
                        f"Callout boxes {a} and {b} overlap or lack 12px pad (overlap={horiz_overlap:.2f}px)",
                    )

            axis_labels = [t for t in texts if t["text"] == "-110 dBm"]
            self.assertTrue(axis_labels, f"Expected '-110 dBm' y-axis label, saw {text_values}")
            lbl = axis_labels[-1]
            tick_left = geom["pL"] - 6
            clearance = tick_left - lbl["right"]
            self.assertEqual(lbl["textAlign"], "right")
            self.assertGreater(
                lbl["left"],
                0.0,
                f"Expected positive left margin for '-110 dBm', got left={lbl['left']:.2f}",
            )
            self.assertGreater(
                clearance,
                0.0,
                f"Expected positive tick clearance for '-110 dBm', got {clearance:.2f}px",
            )
            self.assertGreaterEqual(
                clearance,
                5.5,
                f"Expected ~6px tick clearance for '-110 dBm', got {clearance:.2f}px",
            )
        finally:
            ctx.close()

    def test_boot_band_labels_fit_columns_without_overlap_across_viewports(self):
        viewports = [
            (360, 780, "LTE", "ISM 2.4G", "U-NII 5G"),
            (390, 844, "LTE", "ISM 2.4G", "U-NII 5G"),
            (412, 915, "LTE", "ISM 2.4G", "U-NII 5G"),
            (768, 1024, "LTE 700-2690", "ISM 2.4G", "U-NII 5G"),
        ]
        for width, height, exp_a, exp_b, exp_c in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                ctx = self.browser.new_context(viewport={"width": width, "height": height})
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                _install_api_stubs(page)
                page.add_init_script(
                    """
                    (function() {
                        window.__bootCurTexts = [];
                        window.__bootLastTexts = [];
                        var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                        CanvasRenderingContext2D.prototype.clearRect = function() {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                if (window.__bootCurTexts.length) {
                                    window.__bootLastTexts = window.__bootCurTexts;
                                }
                                window.__bootCurTexts = [];
                            }
                            return origClearRect.apply(this, arguments);
                        };
                        var origFillText = CanvasRenderingContext2D.prototype.fillText;
                        CanvasRenderingContext2D.prototype.fillText = function(text, x, y, maxWidth) {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                var s = String(text);
                                var measuredW = this.measureText(s).width;
                                var hasMaxW = (typeof maxWidth === 'number' && isFinite(maxWidth));
                                var renderedW = hasMaxW ? Math.min(measuredW, maxWidth) : measuredW;
                                window.__bootCurTexts.push({
                                    text: s,
                                    x: x,
                                    y: y,
                                    measuredWidth: measuredW,
                                    maxWidth: hasMaxW ? maxWidth : null,
                                    renderedWidth: renderedW,
                                    left: x,
                                    right: x + renderedW
                                });
                            }
                            return origFillText.apply(this, arguments);
                        };
                    })();
                    """
                )
                try:
                    page.goto(self.base_url, wait_until="load")
                    page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
                    # Wait past frameP > 0.2 ramp so band labels are drawn
                    page.wait_for_timeout(900)
                    snap = page.evaluate(
                        """() => ({
                            geom: window.__bootGeom,
                            texts: window.__bootLastTexts
                        })"""
                    )
                    self.assertEqual(errors, [], f"Unexpected page errors at {width}x{height}: {errors}")

                    geom = snap["geom"]
                    texts = snap["texts"]
                    pL = geom["pL"]
                    pR = geom["pR"]
                    pBot = geom["pBot"]
                    pW = pR - pL
                    bd1 = pL + (30.0 / 119.0) * pW
                    bd2 = pL + (70.0 / 119.0) * pW

                    band_y = pBot - 10
                    band_texts = [t for t in texts if abs(t["y"] - band_y) < 0.5]
                    band_texts.sort(key=lambda t: t["x"])
                    self.assertEqual(
                        len(band_texts),
                        3,
                        f"Expected 3 band labels at y={band_y} for {width}x{height}, got {band_texts}",
                    )

                    lbl_a, lbl_b, lbl_c = band_texts
                    self.assertEqual(lbl_a["text"], exp_a)
                    self.assertEqual(lbl_b["text"], exp_b)
                    self.assertEqual(lbl_c["text"], exp_c)

                    columns = [
                        ("Band A", lbl_a, pL, bd1),
                        ("Band B", lbl_b, bd1, bd2),
                        ("Band C", lbl_c, bd2, pR),
                    ]
                    for name, lbl, col_start, col_end in columns:
                        self.assertIsNotNone(
                            lbl["maxWidth"],
                            f"{name} at {width}x{height} missing maxWidth clamp",
                        )
                        self.assertGreater(lbl["maxWidth"], 0.0)
                        self.assertGreater(
                            lbl["left"],
                            col_start,
                            f"{name} starts before column left at {width}x{height}: {lbl}",
                        )
                        clearance = col_end - lbl["right"]
                        self.assertGreaterEqual(
                            clearance,
                            6.0,
                            f"{name} at {width}x{height} lacks >=6px divider clearance "
                            f"(right={lbl['right']:.2f}, col_end={col_end:.2f}, clearance={clearance:.2f}px)",
                        )
                        self.assertLessEqual(
                            lbl["left"] + lbl["maxWidth"],
                            col_end - 6.0 + 1e-6,
                            f"{name} maxWidth extends too close to divider at {width}x{height}",
                        )

                    self.assertGreater(
                        lbl_b["left"] - lbl_a["right"],
                        0.0,
                        f"Band A and Band B overlap at {width}x{height}: {lbl_a} vs {lbl_b}",
                    )
                    self.assertGreater(
                        lbl_c["left"] - lbl_b["right"],
                        0.0,
                        f"Band B and Band C overlap at {width}x{height}: {lbl_b} vs {lbl_c}",
                    )
                finally:
                    ctx.close()

    def test_boot_callouts_anchored_in_header_reserve_across_viewports(self):
        viewports = [
            (1920, 1200),
            (1280, 800),
            (1024, 600),
            (960, 600),
            (360, 640),
        ]
        for width, height in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                ctx = self.browser.new_context(viewport={"width": width, "height": height})
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                _install_api_stubs(page)
                page.add_init_script(
                    """
                    (function() {
                        window.__bootCurFrame = { boxes: [], stems: [], chips: [] };
                        window.__bootLastFrame = { boxes: [], stems: [], chips: [] };
                        var curPath = [];
                        var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                        CanvasRenderingContext2D.prototype.clearRect = function() {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                if (window.__bootCurFrame.boxes.length || window.__bootCurFrame.stems.length || window.__bootCurFrame.chips.length) {
                                    window.__bootLastFrame = window.__bootCurFrame;
                                }
                                window.__bootCurFrame = { boxes: [], stems: [], chips: [] };
                            }
                            return origClearRect.apply(this, arguments);
                        };
                        var origBeginPath = CanvasRenderingContext2D.prototype.beginPath;
                        CanvasRenderingContext2D.prototype.beginPath = function() {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                curPath = [];
                            }
                            return origBeginPath.apply(this, arguments);
                        };
                        var origMoveTo = CanvasRenderingContext2D.prototype.moveTo;
                        CanvasRenderingContext2D.prototype.moveTo = function(x, y) {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                curPath.push({ op: 'M', x: x, y: y });
                            }
                            return origMoveTo.apply(this, arguments);
                        };
                        var origLineTo = CanvasRenderingContext2D.prototype.lineTo;
                        CanvasRenderingContext2D.prototype.lineTo = function(x, y) {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                curPath.push({ op: 'L', x: x, y: y });
                            }
                            return origLineTo.apply(this, arguments);
                        };
                        var origStroke = CanvasRenderingContext2D.prototype.stroke;
                        CanvasRenderingContext2D.prototype.stroke = function() {
                            if (
                                this.canvas &&
                                this.canvas.id === 'bootCanvas' &&
                                String(this.strokeStyle).replace(/\\s+/g, '') === 'rgba(45,204,211,0.82)' &&
                                curPath.length === 3
                            ) {
                                window.__bootCurFrame.stems.push(curPath.slice());
                            }
                            return origStroke.apply(this, arguments);
                        };
                        var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas && this.canvas.id === 'bootCanvas') {
                                if (this.fillStyle === '#0a101d' && w === 136 && (h === 28 || h === 18)) {
                                    window.__bootCurFrame.boxes.push({ x: x, y: y, w: w, h: h });
                                } else if (this.fillStyle === '#0b1120' && w === 84 && h === 16) {
                                    window.__bootCurFrame.chips.push({ x: x, y: y, w: w, h: h });
                                }
                            }
                            return origFillRect.apply(this, arguments);
                        };
                    })();
                    """
                )
                try:
                    page.goto(self.base_url, wait_until="load")
                    page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
                    # Wait past initial acquisition sweep (1.48s) so all bins are armed
                    page.wait_for_timeout(1700)
                    page.route("**/api/stage2**", lambda route: route.abort())
                    now_s = int(time.time())
                    page.evaluate(
                        """(payload) => {
                            window.bootFeed(payload);
                        }""",
                        {
                            "state": {
                                "wifi": "LIVE",
                                "lte": "STANDBY",
                                "ble": "STANDBY",
                                "gnss": "LIVE",
                                "rtl_sdr": "STANDBY",
                                "sdcard": "LIVE",
                                "wifi_networks": 3,
                                "lte_cells": [],
                            },
                            "wifi": [
                                {
                                    "bssid": "aa:bb:cc:dd:ee:21",
                                    "ssid": "NearMax_14",
                                    "rssi": -14,
                                    "mhz": 2437,
                                    "last": now_s,
                                },
                                {
                                    "bssid": "aa:bb:cc:dd:ee:22",
                                    "ssid": "Strong5G_22",
                                    "rssi": -22,
                                    "mhz": 5500,
                                    "last": now_s,
                                },
                            ],
                            "ring": ["ring_001.bin"],
                        },
                    )
                    page.wait_for_timeout(450)
                    snap = page.evaluate(
                        """() => ({
                            geom: window.__bootGeom,
                            frame: window.__bootLastFrame
                        })"""
                    )
                    self.assertEqual(errors, [], f"Unexpected page errors at {width}x{height}: {errors}")

                    geom = snap["geom"]
                    frame = snap["frame"]
                    boxes = frame["boxes"]
                    stems = frame["stems"]
                    chips = frame["chips"]

                    for key in ("headerReserve", "calloutY", "calloutH"):
                        self.assertIn(key, geom, f"Missing {key} on window.__bootGeom at {width}x{height}")

                    dbm10_y = geom["baseNear"] - geom["peakH"]
                    min_y = geom["pTop"] + 44
                    max_bot = dbm10_y - 4
                    callout_y = geom["calloutY"]
                    callout_h = geom["calloutH"]

                    if (width, height) == (1920, 1200):
                        self.assertEqual(callout_h, 28)
                        self.assertEqual(callout_y, geom["pTop"] + 48)
                    elif (width, height) in ((1280, 800), (1024, 600), (960, 600)):
                        self.assertEqual(callout_h, 18)

                    if callout_h > 0:
                        self.assertIn(callout_h, (18, 28))
                        self.assertGreaterEqual(
                            callout_y,
                            min_y,
                            f"calloutY {callout_y} overlaps sweep chip reserve ({min_y}) at {width}x{height}",
                        )
                        self.assertLessEqual(
                            callout_y + callout_h,
                            max_bot,
                            f"callout bottom {callout_y + callout_h} intrudes below -10 dBm reserve ({max_bot}) at {width}x{height}",
                        )
                        self.assertGreaterEqual(
                            len(boxes),
                            1,
                            f"Expected at least 1 callout box at {width}x{height}, got {boxes}",
                        )
                        self.assertGreaterEqual(
                            len(chips),
                            1,
                            f"Expected at least 1 sweep chip at {width}x{height}, got {chips}",
                        )
                        self.assertEqual(len(stems), len(boxes))
                        expected_elbow_y = callout_y + round(callout_h / 2)
                        for box in boxes:
                            self.assertEqual(box["y"], callout_y)
                            self.assertEqual(box["h"], callout_h)
                            self.assertGreaterEqual(box["y"], min_y)
                            self.assertLessEqual(box["y"] + box["h"], max_bot)
                            for chip in chips:
                                self.assertGreaterEqual(
                                    box["y"],
                                    chip["y"] + chip["h"],
                                    f"Callout box {box} intersects sweep chip {chip} at {width}x{height}",
                                )
                        for stem in stems:
                            start_pt, elbow_pt, end_pt = stem
                            self.assertEqual(elbow_pt["y"], expected_elbow_y)
                            self.assertEqual(end_pt["y"], expected_elbow_y)
                            self.assertGreaterEqual(
                                start_pt["y"],
                                elbow_pt["y"],
                                f"Leader stem inverted downward at {width}x{height}: {stem}",
                            )
                    else:
                        self.assertEqual(
                            boxes,
                            [],
                            f"Expected suppressed callout boxes when calloutH == 0 at {width}x{height}",
                        )
                        self.assertEqual(
                            stems,
                            [],
                            f"Expected suppressed leader stems when calloutH == 0 at {width}x{height}",
                        )
                finally:
                    ctx.close()

    def test_all_14_canvases_dpr_scaling_and_css_labels_tablet_and_mobile(self):
        from tests.test_responsive_canvas_sizing_and_hit_tests import (
            _install_full_telemetry_stubs,
        )

        view_canvases = [
            ("hud", ["hudScopeC", "tlc", "opCanvas", "spk"]),
            ("wifi", ["heatC"]),
            ("lte", ["phyBig", "lteC"]),
            ("fx", ["wf", "heat"]),
            ("field", ["field"]),
            ("graph", ["graphC", "sigC"]),
        ]
        # Canvases that always draw text labels in their active view
        label_canvases = {
            "hudScopeC",
            "tlc",
            "spk",
            "heatC",
            "phyBig",
            "lteC",
            "wf",
            "heat",
            "graphC",
            "sigC",
            "dwC",
        }
        field_payload = json.dumps(_make_field_payload())

        for vw, vh, dpr in ((1280, 800, 2), (390, 844, 2), (390, 844, 3)):
            expected_dpr = min(dpr, 2)
            with self.subTest(viewport=f"{vw}x{vh}@dpr{dpr}"):
                ctx = self.browser.new_context(
                    viewport={"width": vw, "height": vh},
                    device_scale_factor=dpr,
                )
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.add_init_script(
                    """(function() {
                        window.__dprFontLog = {};
                        var origFillText = CanvasRenderingContext2D.prototype.fillText;
                        CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                            var cv = this.canvas;
                            if (cv && cv.id) {
                                var m = String(this.font || '').match(/(\\d+(?:\\.\\d+)?)px/);
                                if (m) {
                                    if (!window.__dprFontLog[cv.id]) window.__dprFontLog[cv.id] = [];
                                    window.__dprFontLog[cv.id].push(parseFloat(m[1]));
                                }
                            }
                            return origFillText.apply(this, arguments);
                        };
                    })();"""
                )
                _install_full_telemetry_stubs(page)
                page.route(
                    "**/api/field",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=field_payload,
                    ),
                )
                try:
                    # 1. Verify #bootCanvas before entering deck
                    page.goto(self.base_url, wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_timeout(450)
                    boot_m = page.evaluate(
                        """() => {
                            var cv = document.getElementById('bootCanvas');
                            return {
                                attrW: cv.width,
                                attrH: cv.height,
                                clientW: cv.clientWidth,
                                clientH: cv.clientHeight,
                                logW: cv._logW,
                                logH: cv._logH,
                                dprUsed: cv._dpr
                            };
                        }"""
                    )
                    self.assertEqual(boot_m["dprUsed"], expected_dpr)
                    self.assertAlmostEqual(
                        boot_m["attrW"],
                        round(boot_m["clientW"] * expected_dpr),
                        delta=1,
                        msg=f"#bootCanvas width mismatch at {vw}x{vh}@dpr{dpr}: {boot_m}",
                    )
                    self.assertAlmostEqual(
                        boot_m["attrH"],
                        round(boot_m["clientH"] * expected_dpr),
                        delta=1,
                        msg=f"#bootCanvas height mismatch at {vw}x{vh}@dpr{dpr}: {boot_m}",
                    )

                    # Enter deck
                    page.locator("#enterB").click()
                    page.wait_for_timeout(520)
                    page.evaluate(
                        """() => {
                            if (typeof poll === 'function') poll();
                            if (typeof fm === 'function') fm('graph');
                            if (typeof fetchINS === 'function') fetchINS();
                        }"""
                    )
                    page.wait_for_function(
                        "() => window.M && window.HUD_CONS && window.HUD_CONS.length > 0",
                        timeout=5000,
                    )
                    page.wait_for_timeout(200)

                    checked = {"bootCanvas"}
                    # 2. Verify all 12 view canvases across tabs
                    for view_name, cids in view_canvases:
                        page.evaluate(
                            """(v) => {
                                window.__dprFontLog = {};
                                setView(v);
                                if (v === 'hud') {
                                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                                    if (typeof spark === 'function') spark();
                                    if (typeof timeline === 'function') timeline(window._renderCons || [], (window.M && window.M.watchdog && window.M.watchdog.alerts) || []);
                                }
                                if (v === 'wifi' && typeof drawHeat === 'function') drawHeat();
                                if (v === 'lte') {
                                    if (typeof drawLTETruth === 'function') drawLTETruth();
                                    if (typeof renderLte === 'function') renderLte();
                                }
                                if (v === 'fx' && typeof drawFx2 === 'function') drawFx2();
                                if (v === 'field' && typeof syncFieldSize === 'function') syncFieldSize();
                                if (v === 'graph') {
                                    if (typeof loadGraph === 'function') loadGraph();
                                    if (typeof drawSigLab === 'function') drawSigLab(true);
                                }
                            }""",
                            view_name,
                        )
                        page.wait_for_timeout(260)
                        metrics = page.evaluate(
                            """(cids) => {
                                var out = {};
                                for (var i = 0; i < cids.length; i++) {
                                    var id = cids[i];
                                    var cv = document.getElementById(id);
                                    var fonts = window.__dprFontLog[id] || [];
                                    var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                                    var cw = cv.clientWidth;
                                    var ch = cv.clientHeight;
                                    var logW = cv._logW || cw;
                                    var scaleX = cw > 0 ? (logW / cw) : 0;
                                    out[id] = {
                                        attrW: cv.width,
                                        attrH: cv.height,
                                        clientW: cw,
                                        clientH: ch,
                                        logW: cv._logW,
                                        logH: cv._logH,
                                        dprUsed: cv._dpr,
                                        minFontPx: minFont,
                                        effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null
                                    };
                                }
                                if (cids.indexOf('field') >= 0 && window.FIMG) {
                                    out._FIMG = {
                                        w: window.FIMG.width,
                                        h: window.FIMG.height,
                                        dpr: window.FIMG._dpr,
                                        FW: window.FW,
                                        FH: window.FH
                                    };
                                }
                                return out;
                            }""",
                            cids,
                        )
                        for cid in cids:
                            checked.add(cid)
                            m = metrics[cid]
                            self.assertGreater(m["clientW"], 0, f"#{cid} zero clientWidth at {vw}x{vh}@dpr{dpr}")
                            self.assertGreater(m["clientH"], 0, f"#{cid} zero clientHeight at {vw}x{vh}@dpr{dpr}")
                            self.assertEqual(m["dprUsed"], expected_dpr, f"#{cid} dprUsed mismatch at {vw}x{vh}@dpr{dpr}: {m}")
                            self.assertAlmostEqual(
                                m["attrW"],
                                round(m["clientW"] * expected_dpr),
                                delta=2,
                                msg=f"#{cid} width != clientWidth*min(dpr,2) at {vw}x{vh}@dpr{dpr}: {m}",
                            )
                            self.assertAlmostEqual(
                                m["attrH"],
                                round(m["clientH"] * expected_dpr),
                                delta=2,
                                msg=f"#{cid} height != clientHeight*min(dpr,2) at {vw}x{vh}@dpr{dpr}: {m}",
                            )
                            if cid in label_canvases:
                                self.assertIsNotNone(
                                    m["effMinFontCssPx"],
                                    f"#{cid} drew no labels at {vw}x{vh}@dpr{dpr}: {m}",
                                )
                                self.assertGreaterEqual(
                                    m["effMinFontCssPx"],
                                    9.0,
                                    f"#{cid} label shrank below 9 CSS px at {vw}x{vh}@dpr{dpr}: {m}",
                                )
                        if "_FIMG" in metrics:
                            fm_m = metrics["_FIMG"]
                            self.assertEqual(fm_m["dpr"], expected_dpr)
                            self.assertEqual(fm_m["w"], round(fm_m["FW"] * expected_dpr))
                            self.assertEqual(fm_m["h"], round(fm_m["FH"] * expected_dpr))

                    # 3. Verify #dwC in contact drawer
                    page.evaluate(
                        """() => {
                            window.__dprFontLog = {};
                            if (typeof openDrawer === 'function') openDrawer('w:aa:bb:cc:dd:ee:01');
                        }"""
                    )
                    page.wait_for_function(
                        "() => document.getElementById('drawer').style.display === 'block'",
                        timeout=5000,
                    )
                    page.wait_for_timeout(160)
                    dw_m = page.evaluate(
                        """() => {
                            var cv = document.getElementById('dwC');
                            var fonts = window.__dprFontLog['dwC'] || [];
                            var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                            var cw = cv.clientWidth;
                            var logW = cv._logW || cw;
                            var scaleX = cw > 0 ? (logW / cw) : 0;
                            return {
                                attrW: cv.width,
                                attrH: cv.height,
                                clientW: cw,
                                clientH: cv.clientHeight,
                                dprUsed: cv._dpr,
                                effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null
                            };
                        }"""
                    )
                    checked.add("dwC")
                    self.assertEqual(len(checked), 14)
                    self.assertEqual(dw_m["dprUsed"], expected_dpr)
                    self.assertAlmostEqual(dw_m["attrW"], round(dw_m["clientW"] * expected_dpr), delta=2)
                    self.assertAlmostEqual(dw_m["attrH"], round(dw_m["clientH"] * expected_dpr), delta=2)
                    self.assertIsNotNone(dw_m["effMinFontCssPx"])
                    self.assertGreaterEqual(dw_m["effMinFontCssPx"], 9.0)
                    self.assertEqual(errors, [], f"Unexpected page errors at {vw}x{vh}@dpr{dpr}: {errors}")
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
