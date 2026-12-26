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

    def test_exit_morph_clears_bootz_backdrop_and_fades_full_canvas(self):
        ctx, page = self._open_page(1280, 800)
        try:
            pre = page.evaluate(
                """() => {
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                var op = document.getElementById('bootOpStage');
                var c2d = cv.getContext('2d');
                var g = window.__bootGeom;
                var yBelow = Math.min(cv.height - 2, Math.max(Math.round(g.pTop) + 24, cv.height - 16));
                return {
                    bootzBg: getComputedStyle(bz).backgroundColor,
                    canvasZ: getComputedStyle(cv).zIndex,
                    opZ: getComputedStyle(op).zIndex,
                    aAbove: c2d.getImageData(2, 2, 1, 1).data[3],
                    aBelow: c2d.getImageData(2, yBelow, 1, 1).data[3],
                    yBelow: yBelow,
                    pTop: g.pTop
                };
            }"""
            )
            self.assertEqual(pre["bootzBg"], "rgb(0, 0, 0)")
            self.assertEqual(pre["canvasZ"], "1")
            self.assertEqual(pre["opZ"], "2")
            self.assertGreater(pre["yBelow"], pre["pTop"])
            self.assertEqual(pre["aAbove"], 255)
            self.assertEqual(pre["aBelow"], 255)

            page.evaluate(
                """(yBelow) => {
                window.__morphSamples = [];
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                var c2d = cv.getContext('2d');
                var tStart = Date.now();
                function sampleNow() {
                    if (!bz || !bz.parentNode) return;
                    window.__morphSamples.push({
                        dt: Date.now() - tStart,
                        bootzBg: getComputedStyle(bz).backgroundColor,
                        aAbove: c2d.getImageData(2, 2, 1, 1).data[3],
                        aBelow: c2d.getImageData(2, yBelow, 1, 1).data[3]
                    });
                }
                function watch() {
                    if (!bz || !bz.parentNode) return;
                    sampleNow();
                    requestAnimationFrame(watch);
                }
                document.getElementById('enterB').click();
                sampleNow();
                requestAnimationFrame(watch);
            }""",
                pre["yBelow"],
            )
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            samples = page.evaluate("() => window.__morphSamples")
            self.assertGreaterEqual(len(samples), 3, f"Expected multiple morph frames, got {samples}")
            prev_above = 255
            prev_below = 255
            for s in samples:
                self.assertEqual(
                    s["bootzBg"],
                    "rgba(0, 0, 0, 0)",
                    f"#bootz.morph should be transparent during morph: {s}",
                )
                self.assertLessEqual(
                    abs(s["aAbove"] - s["aBelow"]),
                    2,
                    f"Above-pTop and below-pTop alpha diverged during morph: {s}",
                )
                self.assertLessEqual(
                    s["aAbove"],
                    prev_above,
                    f"#bootCanvas alpha above pTop increased during morph: {samples}",
                )
                self.assertLessEqual(
                    s["aBelow"],
                    prev_below,
                    f"#bootCanvas alpha below pTop increased during morph: {samples}",
                )
                prev_above = s["aAbove"]
                prev_below = s["aBelow"]
            self.assertEqual(samples[0]["aAbove"], 255)
            self.assertEqual(samples[0]["aBelow"], 255)
            mid_samples = [
                s for s in samples if 0 < s["aAbove"] < 255 and 0 < s["aBelow"] < 255
            ]
            self.assertTrue(
                len(mid_samples) >= 1,
                f"Expected intermediate fade alpha samples during morph, got {samples}",
            )
            self.assertLess(
                samples[-1]["aAbove"],
                128,
                f"Expected #bootCanvas alpha above pTop to fade substantially before removal: {samples}",
            )
            self.assertLess(
                samples[-1]["aBelow"],
                128,
                f"Expected #bootCanvas alpha below pTop to fade substantially before removal: {samples}",
            )
        finally:
            ctx.close()

        # Deterministically verify mid-fade and full fade to alpha 0 at mU >= 1
        # without depending on a real-time rAF landing in the 20ms [420ms, 440ms] window.
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        _install_api_stubs(page)
        page.add_init_script(
            """
            (function() {
                var origNow = Date.now;
                window.__nowOffset = 0;
                Date.now = function() {
                    return origNow() + window.__nowOffset;
                };
            })();
            """
        )
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                var cv = document.getElementById('bootCanvas');
                if (!cv || !window.__bootGeom) return false;
                return cv.getContext('2d').getImageData(2, 2, 1, 1).data[3] === 255;
            }""",
                timeout=3000,
            )
            phases = page.evaluate(
                """() => new Promise(function(resolve) {
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                var c2d = cv.getContext('2d');
                var g = window.__bootGeom;
                var yBelow = Math.min(cv.height - 2, Math.max(Math.round(g.pTop) + 24, cv.height - 16));
                function snap() {
                    return {
                        attached: !!(bz && bz.parentNode),
                        bootzBg: bz ? getComputedStyle(bz).backgroundColor : '',
                        aAbove: c2d.getImageData(2, 2, 1, 1).data[3],
                        aBelow: c2d.getImageData(2, yBelow, 1, 1).data[3]
                    };
                }
                document.getElementById('enterB').click();
                var start = snap();
                window.__nowOffset += 290;
                requestAnimationFrame(function() {
                    var mid = snap();
                    window.__nowOffset += 150;
                    requestAnimationFrame(function() {
                        var end = snap();
                        resolve({start: start, mid: mid, end: end});
                    });
                });
            })"""
            )
            self.assertTrue(phases["start"]["attached"])
            self.assertEqual(phases["start"]["bootzBg"], "rgba(0, 0, 0, 0)")
            self.assertEqual(phases["start"]["aAbove"], 255)
            self.assertEqual(phases["start"]["aBelow"], 255)

            self.assertTrue(phases["mid"]["attached"])
            self.assertEqual(phases["mid"]["bootzBg"], "rgba(0, 0, 0, 0)")
            self.assertGreater(phases["mid"]["aAbove"], 0)
            self.assertLess(phases["mid"]["aAbove"], 255)
            self.assertLessEqual(
                abs(phases["mid"]["aAbove"] - phases["mid"]["aBelow"]),
                2,
                f"Mid-morph alpha diverged across pTop: {phases}",
            )

            self.assertTrue(phases["end"]["attached"])
            self.assertEqual(phases["end"]["bootzBg"], "rgba(0, 0, 0, 0)")
            self.assertEqual(
                phases["end"]["aAbove"],
                0,
                f"Expected #bootCanvas alpha above pTop to reach 0 at mU >= 1: {phases}",
            )
            self.assertEqual(
                phases["end"]["aBelow"],
                0,
                f"Expected #bootCanvas alpha below pTop to reach 0 at mU >= 1: {phases}",
            )
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
        finally:
            ctx.close()

    def test_exit_morph_primes_canvas_after_resize_and_guards_missing_2d_context(self):
        # 1) Resizing right before done() must prime #bootCanvas opaque black synchronously
        ctx, page = self._open_page(1280, 800)
        try:
            page.set_viewport_size({"width": 1024, "height": 768})
            immediate = page.evaluate(
                """() => {
                var bz = document.getElementById('bootz');
                var cv = document.getElementById('bootCanvas');
                var c2d = cv.getContext('2d');
                document.getElementById('enterB').click();
                var yBelow = Math.max(2, cv.height - 8);
                return {
                    hasMorph: bz.className.indexOf('morph') >= 0,
                    bootzBg: getComputedStyle(bz).backgroundColor,
                    aAbove: c2d.getImageData(2, 2, 1, 1).data[3],
                    aBelow: c2d.getImageData(2, yBelow, 1, 1).data[3]
                };
            }"""
            )
            self.assertTrue(immediate["hasMorph"])
            self.assertEqual(immediate["bootzBg"], "rgba(0, 0, 0, 0)")
            self.assertEqual(immediate["aAbove"], 255)
            self.assertEqual(immediate["aBelow"], 255)
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
        finally:
            ctx.close()

        # 2) Unavailable 2D context must keep #bootz opaque until 440ms removal
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.add_init_script(
            """
            (function() {
                var origGetContext = HTMLCanvasElement.prototype.getContext;
                HTMLCanvasElement.prototype.getContext = function(type) {
                    if (this && this.id === 'bootCanvas' && type === '2d') {
                        return null;
                    }
                    return origGetContext.apply(this, arguments);
                };
            })();
            """
        )
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_timeout(200)
            morph_state = page.evaluate(
                """() => {
                var bz = document.getElementById('bootz');
                document.getElementById('enterB').click();
                return {
                    hasMorph: bz.className.indexOf('morph') >= 0,
                    bootzBg: getComputedStyle(bz).backgroundColor
                };
            }"""
            )
            self.assertTrue(morph_state["hasMorph"])
            self.assertEqual(morph_state["bootzBg"], "rgb(0, 0, 0)")
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            self.assertEqual(errors, [], f"Unexpected page errors without 2D context: {errors}")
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
                    if (this.canvas && this.canvas.id === 'bootCanvas' && this.fillStyle === '#0a101d' && w === 136 && h === 28) {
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


if __name__ == "__main__":
    unittest.main()
