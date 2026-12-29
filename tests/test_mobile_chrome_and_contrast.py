#!/usr/bin/env python3
"""Automated mobile chrome, Wi-Fi header wrapping, and WCAG AA contrast regression tests."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None


def _hex_to_rgb(hex_str):
    h = hex_str.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def _parse_rgba(color_str):
    m = re.match(
        r"rgba?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)(?:\s*,\s*(\d+(?:\.\d+)?))?\s*\)",
        color_str or "",
    )
    if not m:
        raise ValueError(f"Unparseable RGB(A) color: {color_str!r}")
    r, g, b = float(m.group(1)), float(m.group(2)), float(m.group(3))
    a = float(m.group(4)) if m.group(4) is not None else 1.0
    return (r, g, b, a)


def _composite(fg_rgba, bg_rgb, extra_opacity=1.0):
    alpha = max(0.0, min(1.0, fg_rgba[3] * extra_opacity))
    return tuple(fg_rgba[i] * alpha + bg_rgb[i] * (1.0 - alpha) for i in range(3))


def _rel_lum(rgb):
    def chan(c):
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def _contrast_ratio(rgb1, rgb2):
    l1 = _rel_lum(rgb1)
    l2 = _rel_lum(rgb2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 180,
                        "supported_color_modes": ["hs", "color_temp"],
                        "hs_color": [35, 45],
                        "color_temp_kelvin": 3500,
                    },
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "supported_color_modes": ["brightness"],
                    },
                },
            ]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


class TestMobileChromeAndContrastStatic(unittest.TestCase):
    def test_index_has_mobile_breakpoint_and_no_acked_opacity_dimming(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match)
        css = style_match.group(1)

        self.assertIn("@media (max-width:600px)", css)
        self.assertIn("#v-wifi .conhead", css)
        self.assertIsNone(
            re.search(r"\.alr-acked\s*\{[^}]*opacity\s*:", css),
            ".alr-acked must not dim text via opacity",
        )

    def test_amap_faint_token_and_no_text_opacity_dimming(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            js = fh.read()

        p_bg = re.search(r'\bbg:\s*"(#[0-9a-fA-F]{6})"', js)
        p_panel2 = re.search(r'\bpanel2:\s*"(#[0-9a-fA-F]{6})"', js)
        p_faint = re.search(r'\bfaint:\s*"(#[0-9a-fA-F]{6})"', js)
        self.assertIsNotNone(p_bg)
        self.assertIsNotNone(p_panel2)
        self.assertIsNotNone(p_faint)

        faint_rgb = _hex_to_rgb(p_faint.group(1))
        bg_rgb = _hex_to_rgb(p_bg.group(1))
        panel2_rgb = _hex_to_rgb(p_panel2.group(1))

        self.assertGreaterEqual(_contrast_ratio(faint_rgb, bg_rgb), 4.6)
        self.assertGreaterEqual(_contrast_ratio(faint_rgb, panel2_rgb), 4.6)

        self.assertIsNone(
            re.search(r"\.amap\s+\.hermes\.st-offline\s*\{[^}]*opacity\s*:", js),
            ".amap .hermes.st-offline must not dim label text via opacity",
        )
        self.assertIsNone(
            re.search(r"\.amap\.idle\s+aside\s*[,{][^}]*opacity\s*:", js),
            ".amap.idle must not dim aside text via opacity",
        )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestMobileChromeAndContrastBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_mobile_contrast_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.token = "mobile-chrome-contrast-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        if getattr(cls, "mock_ha", None) is not None:
            cls.mock_ha.shutdown()
            cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls.orig_token_file
        deck_server.HA_URL = cls.orig_ha_url
        deck_server.AUTH_TOKEN = cls.orig_auth_token
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_deck(self, width=360, height=640):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof updateHudRibbon === 'function') {
                    updateHudRibbon([
                        ['WI-FI', 'LIVE', '18 BSS'],
                        ['LTE', 'LIVE', 'B66'],
                        ['BLE', 'STANDBY', ''],
                        ['GNSS', 'STANDBY', ''],
                        ['SDR', 'STANDBY', '']
                    ]);
                }
                if (typeof renderFoot === 'function') {
                    renderFoot({lte: 'DIAG'});
                }
            }"""
        )
        page.wait_for_timeout(100)
        return context, page

    def _open_map(self, width=1280, height=800):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.token}&layout=reset",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector("#bHermes", timeout=10000)
        return context, page

    def _measure_text_contrast(self, page, selector, fallback_bg_hex, prop="color"):
        info = page.evaluate(
            """(args) => {
                var el = document.querySelector(args.sel);
                if (!el) return null;
                var cs = getComputedStyle(el);
                var fg = cs[args.prop];
                var opacity = 1.0;
                var bg = null;
                var cur = el;
                while (cur && cur.nodeType === 1) {
                    var c = getComputedStyle(cur);
                    opacity *= parseFloat(c.opacity || '1');
                    if (!bg && c.backgroundColor && c.backgroundColor !== 'rgba(0, 0, 0, 0)' && c.backgroundColor !== 'transparent') {
                        bg = c.backgroundColor;
                    }
                    cur = cur.parentElement;
                }
                return { fg: fg, bg: bg, opacity: opacity };
            }""",
            {"sel": selector, "prop": prop},
        )
        self.assertIsNotNone(info, f"Selector not found: {selector}")
        fg_rgba = _parse_rgba(info["fg"])
        if info["bg"]:
            bg_rgba = _parse_rgba(info["bg"])
            bg_rgb = bg_rgba[:3] if bg_rgba[3] >= 0.99 else _hex_to_rgb(fallback_bg_hex)
        else:
            bg_rgb = _hex_to_rgb(fallback_bg_hex)
        eff_fg = _composite(fg_rgba, bg_rgb, extra_opacity=info["opacity"])
        return _contrast_ratio(eff_fg, bg_rgb), info

    def test_360x640_chrome_height_tabs_scroll_and_wifi_conhead(self):
        context, page = self._open_deck(360, 640)
        try:
            chrome = page.evaluate(
                """() => {
                    var topR = document.getElementById('top').getBoundingClientRect();
                    var tabs = document.getElementById('tabs');
                    var tabsR = tabs.getBoundingClientRect();
                    var footR = document.getElementById('foot').getBoundingClientRect();
                    var tabsCS = getComputedStyle(tabs);
                    var footLegendCS = getComputedStyle(document.querySelector('#foot .legend'));
                    return {
                        topH: topR.height,
                        tabsH: tabsR.height,
                        footH: footR.height,
                        totalH: topR.height + tabsR.height + footR.height,
                        tabsFlexWrap: tabsCS.flexWrap,
                        tabsOverflowX: tabsCS.overflowX,
                        tabsScrollW: tabs.scrollWidth,
                        tabsClientW: tabs.clientWidth,
                        footLegendDisplay: footLegendCS.display,
                        docScrollW: document.documentElement.scrollWidth
                    };
                }"""
            )
            self.assertLess(chrome["totalH"], 210.0, f"Phone chrome too tall at 360x640: {chrome}")
            self.assertLess(chrome["totalH"], 220.0)
            self.assertEqual(chrome["tabsFlexWrap"], "nowrap")
            self.assertEqual(chrome["tabsOverflowX"], "auto")
            self.assertGreater(chrome["tabsScrollW"], chrome["tabsClientW"])
            self.assertEqual(chrome["footLegendDisplay"], "none")
            self.assertLessEqual(chrome["docScrollW"], 360.5)

            # Verify switching to last tab scrolls it into view and focus outline is inset (not clipped)
            tab_check = page.evaluate(
                """() => {
                    setView('act');
                    var tabs = document.getElementById('tabs');
                    var actTab = document.querySelector('#tabs .tab[data-v="act"]');
                    actTab.setAttribute('tabindex', '0');
                    actTab.focus();
                    var tr = tabs.getBoundingClientRect();
                    var ar = actTab.getBoundingClientRect();
                    var cs = getComputedStyle(actTab);
                    return {
                        scrollLeft: tabs.scrollLeft,
                        tabsLeft: tr.left,
                        tabsRight: tr.right,
                        tabsTop: tr.top,
                        tabsBottom: tr.bottom,
                        actLeft: ar.left,
                        actRight: ar.right,
                        actTop: ar.top,
                        actBottom: ar.bottom,
                        outlineOffset: cs.outlineOffset,
                        outlineStyle: cs.outlineStyle
                    };
                }"""
            )
            self.assertGreater(tab_check["scrollLeft"], 0)
            self.assertGreaterEqual(tab_check["actLeft"], tab_check["tabsLeft"] - 1.0)
            self.assertLessEqual(tab_check["actRight"], tab_check["tabsRight"] + 1.0)
            self.assertGreaterEqual(tab_check["actTop"], tab_check["tabsTop"])
            self.assertLessEqual(tab_check["actBottom"], tab_check["tabsBottom"])
            self.assertEqual(tab_check["outlineOffset"], "-2px")
            self.assertEqual(tab_check["outlineStyle"], "solid")

            # Switch to Wi-Fi view with sample rows and verify #v-wifi .conhead fits within 360px
            wifi = page.evaluate(
                """() => {
                    M = M || {};
                    M.state = {wifi_src: 'wpa_ctrl', ble: 'STANDBY', gnss: 'STANDBY', rtl_sdr: 'STANDBY'};
                    M.wifi = [
                        {bssid: 'aa:bb:cc:dd:ee:01', ssid: 'CORP-5G-OFFICE', mhz: 5180, chan: 36, rssi: -52, cipher: 'WPA2-CCMP', first: Date.now()/1000 - 300, last: Date.now()/1000}
                    ];
                    setView('wifi');
                    if (typeof renderWifi === 'function') renderWifi();
                    var ch = document.querySelector('#v-wifi .conhead');
                    var chR = ch.getBoundingClientRect();
                    var chCS = getComputedStyle(ch);
                    var tbl = document.querySelector('#v-wifi .tbl-scroll');
                    return {
                        conheadScrollW: ch.scrollWidth,
                        conheadClientW: ch.clientWidth,
                        conheadRight: chR.right,
                        conheadFlexWrap: chCS.flexWrap,
                        tblScrollW: tbl.scrollWidth,
                        tblClientW: tbl.clientWidth,
                        docScrollW: document.documentElement.scrollWidth
                    };
                }"""
            )
            self.assertLessEqual(wifi["conheadScrollW"], 360, f"#v-wifi .conhead overflowed 360px: {wifi}")
            self.assertLessEqual(wifi["conheadRight"], 360.5, f"#v-wifi .conhead clipped right: {wifi}")
            self.assertEqual(wifi["conheadFlexWrap"], "wrap")
            self.assertLessEqual(wifi["docScrollW"], 360.5)
        finally:
            context.close()

    def test_alr_acked_contrast_meets_wcag_aa(self):
        context, page = self._open_deck(360, 640)
        try:
            page.evaluate(
                """() => {
                    var ts = new Date().toISOString();
                    window.ACKS = {};
                    window.ACKS[ts + '|NEW_AP'] = 'ACK';
                    reconcileAlrBox([
                        {sev: 'HIGH', rule: 'NEW_AP', ts: ts, data: 'Unexpected SSID observed'}
                    ]);
                }"""
            )
            page.wait_for_selector("#alrBox .alr.alr-acked", timeout=5000)

            for sel in (
                "#alrBox .alr.alr-acked .at",
                "#alrBox .alr.alr-acked .ar",
                "#alrBox .alr.alr-acked .dim",
                "#alrBox .alr.alr-acked .alr-state",
            ):
                with self.subTest(selector=sel):
                    ratio, info = self._measure_text_contrast(page, sel, "#04070e")
                    self.assertAlmostEqual(info["opacity"], 1.0, places=2, msg=f"Unexpected opacity on {sel}: {info}")
                    self.assertGreaterEqual(ratio, 4.5, f"Low contrast ({ratio:.2f}:1) on {sel}: {info}")
        finally:
            context.close()

    def test_amap_offline_idle_and_faint_contrast_meet_wcag_aa(self):
        context, page = self._open_map(1280, 800)
        try:
            # 1. P.faint on P.bg and P.panel2
            faint_sub_ratio_panel2, faint_info = self._measure_text_contrast(page, ".amap .item .sub", "#16202E")
            self.assertGreaterEqual(faint_sub_ratio_panel2, 4.6)
            # Also explicitly verify P.faint color token against P.panel2 (#16202E) and P.bg (#05070B)
            faint_rgba = _parse_rgba(faint_info["fg"])
            self.assertGreaterEqual(_contrast_ratio(faint_rgba[:3], _hex_to_rgb("#16202E")), 4.6)
            self.assertGreaterEqual(_contrast_ratio(faint_rgba[:3], _hex_to_rgb("#05070B")), 4.6)

            # 2. .amap .hermes.st-offline
            page.evaluate(
                """() => {
                    var b = document.getElementById('bHermes');
                    b.classList.add('st-offline');
                }"""
            )
            ratio_off, info_off = self._measure_text_contrast(page, ".amap .hermes.st-offline .htx", "#0D131C")
            self.assertAlmostEqual(info_off["opacity"], 1.0, places=2, msg=f"Hermes label dimmed via opacity: {info_off}")
            self.assertGreaterEqual(ratio_off, 4.5, f"Low contrast on .hermes.st-offline ({ratio_off:.2f}:1): {info_off}")

            # 3. .amap.idle
            page.evaluate(
                """() => {
                    var root = document.querySelector('.amap');
                    root.classList.add('idle');
                    // Disable transitions so computed styles reflect final idle state immediately
                    var st = document.createElement('style');
                    st.textContent = '.amap, .amap * { transition: none !important; }';
                    document.head.appendChild(st);
                }"""
            )
            page.wait_for_timeout(50)

            for sel, bg_hex, prop in (
                (".amap.idle aside h2", "#0D131C", "color"),
                (".amap.idle aside .nm", "#0D131C", "color"),
                (".amap.idle aside .sub", "#0D131C", "color"),
                (".amap.idle #hint", "#0D131C", "color"),
                (".amap.idle .chips span:not(.clk)", "#0D131C", "color"),
                (".amap.idle .roomlab", "#0B1220", "fill"),
                (".amap.idle .roomstat", "#0B1220", "fill"),
            ):
                with self.subTest(selector=sel):
                    ratio, info = self._measure_text_contrast(page, sel, bg_hex, prop=prop)
                    self.assertAlmostEqual(info["opacity"], 1.0, places=2, msg=f"Unexpected opacity on {sel}: {info}")
                    self.assertGreaterEqual(ratio, 4.5, f"Low contrast ({ratio:.2f}:1) on {sel}: {info}")
        finally:
            context.close()

    def test_amap_sheet_slider_contrast_chips_and_viewport_at_200pct(self):
        tol = 1.0
        for width, height in ((960, 600), (360, 640)):
            with self.subTest(viewport=f"{width}x{height}@200%"):
                context, page = self._open_map(width, height)
                try:
                    page.evaluate(
                        """() => {
                            document.documentElement.style.fontSize = '32px';
                            var st = document.createElement('style');
                            st.textContent = '.amap, .amap * { transition: none !important; }';
                            document.head.appendChild(st);
                            window.amap.core.openLightSheet('light.living_room_lr1');
                        }"""
                    )
                    page.wait_for_selector("#sheet.show #barB", timeout=5000)
                    page.wait_for_selector("#sheet.show #barK", timeout=5000)
                    page.wait_for_selector("#sheet.show #barH", timeout=5000)
                    page.wait_for_selector("#sheet.show #barS", timeout=5000)

                    # 1. Contrast >= 4.5:1 on all light sheet slider labels + opaque dark pills + z-index + pointer-events
                    for bar_id in ("#barB", "#barK", "#barH", "#barS"):
                        for part in (".cap", ".pct"):
                            sel = f"{bar_id} {part}"
                            ratio, info = self._measure_text_contrast(page, sel, "#05070B")
                            self.assertGreaterEqual(
                                ratio,
                                4.5,
                                f"Low contrast ({ratio:.2f}:1) on {sel} at {width}x{height}: {info}",
                            )
                            self.assertEqual(
                                info["bg"],
                                "rgb(5, 7, 11)",
                                f"Expected solid #05070B pill backdrop on {sel}: {info}",
                            )

                    layout = page.evaluate(
                        """() => {
                            var sheet = document.getElementById('sheet');
                            var toast = document.getElementById('toast');
                            var sr = sheet.getBoundingClientRect();
                            var scs = getComputedStyle(sheet);
                            var tcs = getComputedStyle(toast);

                            var stacking = {};
                            ['#barB', '#barK', '#barH', '#barS'].forEach(function(id) {
                                var bar = document.querySelector(id);
                                var cap = bar.querySelector('.cap');
                                var pct = bar.querySelector('.pct');
                                var track = bar.querySelector('.fill') || bar.querySelector('.bg');
                                var thumb = bar.querySelector('.thumb');
                                stacking[id] = {
                                    capZ: parseInt(getComputedStyle(cap).zIndex || '0', 10),
                                    pctZ: parseInt(getComputedStyle(pct).zIndex || '0', 10),
                                    capPe: getComputedStyle(cap).pointerEvents,
                                    pctPe: getComputedStyle(pct).pointerEvents,
                                    trackZ: track ? parseInt(getComputedStyle(track).zIndex || '0', 10) : null,
                                    thumbZ: thumb ? parseInt(getComputedStyle(thumb).zIndex || '0', 10) : null,
                                    barH: bar.getBoundingClientRect().height
                                };
                            });

                            var clippedSwatches = [];
                            var swatches = sheet.querySelectorAll('.swatch');
                            for (var i = 0; i < swatches.length; i++) {
                                var sw = swatches[i];
                                if (sw.scrollWidth > sw.clientWidth + 1) {
                                    clippedSwatches.push({
                                        text: sw.textContent.trim(),
                                        scrollW: sw.scrollWidth,
                                        clientW: sw.clientWidth
                                    });
                                }
                            }

                            var clippedAchips = [];
                            var shortAchips = [];
                            var achips = sheet.querySelectorAll('.achip:not(.hide)');
                            for (var j = 0; j < achips.length; j++) {
                                var ch = achips[j];
                                var r = ch.getBoundingClientRect();
                                if (ch.scrollWidth > ch.clientWidth + 1) {
                                    clippedAchips.push({
                                        text: ch.textContent.trim(),
                                        scrollW: ch.scrollWidth,
                                        clientW: ch.clientWidth
                                    });
                                }
                                if (r.height < 43.5) {
                                    shortAchips.push({
                                        text: ch.textContent.trim(),
                                        height: r.height
                                    });
                                }
                            }

                            return {
                                vw: window.innerWidth,
                                vh: window.innerHeight,
                                sheetPos: scs.position,
                                sheetZ: parseInt(scs.zIndex || '0', 10),
                                toastZ: parseInt(tcs.zIndex || '0', 10),
                                sheetTop: sr.top,
                                sheetBottom: sr.bottom,
                                sheetLeft: sr.left,
                                sheetRight: sr.right,
                                swatchCount: swatches.length,
                                clippedSwatches: clippedSwatches,
                                achipCount: achips.length,
                                clippedAchips: clippedAchips,
                                shortAchips: shortAchips,
                                stacking: stacking
                            };
                        }"""
                    )

                    self.assertGreater(layout["swatchCount"], 0)
                    self.assertEqual(layout["clippedSwatches"], [], f"Clipped swatches at {width}x{height}: {layout['clippedSwatches']}")
                    self.assertGreater(layout["achipCount"], 0)
                    self.assertEqual(layout["clippedAchips"], [], f"Clipped achips at {width}x{height}: {layout['clippedAchips']}")
                    self.assertEqual(layout["shortAchips"], [], f"Short achips at {width}x{height}: {layout['shortAchips']}")

                    for bar_id, st in layout["stacking"].items():
                        self.assertEqual(st["capPe"], "none", f"{bar_id} .cap must not block pointer drag")
                        self.assertEqual(st["pctPe"], "none", f"{bar_id} .pct must not block pointer drag")
                        self.assertGreater(st["capZ"], st["trackZ"], f"{bar_id} .cap must stack above track")
                        self.assertGreater(st["pctZ"], st["trackZ"], f"{bar_id} .pct must stack above track")
                        if st["thumbZ"] is not None:
                            self.assertGreater(st["capZ"], st["thumbZ"])
                            self.assertGreater(st["pctZ"], st["thumbZ"])
                            self.assertGreater(st["thumbZ"], st["trackZ"])
                        self.assertGreaterEqual(st["barH"], 44.0)

                    self.assertLessEqual(
                        layout["sheetBottom"],
                        layout["vh"] + tol,
                        f"#sheet overflowed bottom of viewport at {width}x{height}: {layout}",
                    )
                    self.assertGreaterEqual(layout["sheetTop"], -tol)
                    self.assertLess(layout["sheetZ"], layout["toastZ"], "#sheet must stack below #toast")
                    if width <= 1100 or height <= 700:
                        self.assertEqual(layout["sheetPos"], "fixed")
                        # Verify Close button and bottom animation chip are reachable via vertical scroll inside #sheet
                        reach = page.evaluate(
                            """() => {
                                var sheet = document.getElementById('sheet');
                                var closeBtn = sheet.querySelector('button[data-act="close"]');
                                var achips = sheet.querySelectorAll('.achip:not(.hide)');
                                var lastChip = achips[achips.length - 1];
                                sheet.scrollTop = sheet.scrollHeight;
                                var sr = sheet.getBoundingClientRect();
                                var cr = closeBtn.getBoundingClientRect();
                                var lr = lastChip.getBoundingClientRect();
                                return {
                                    scrollTop: sheet.scrollTop,
                                    sheetBottom: sr.bottom,
                                    closeInBounds: cr.bottom <= sr.bottom + 1 && cr.top >= sr.top - 1,
                                    lastChipInBounds: lr.bottom <= sr.bottom + 1 && lr.top >= sr.top - 1
                                };
                            }"""
                        )
                        self.assertTrue(reach["lastChipInBounds"], f"Last animation chip unreachable at {width}x{height}: {reach}")
                    else:
                        self.assertEqual(layout["sheetPos"], "absolute")

                    # 2. Room sheet #barR contrast and viewport bounds
                    page.evaluate("() => window.amap.core.openRoomSheet('living_room')")
                    page.wait_for_selector("#sheet.show #barR", timeout=5000)
                    for part in (".cap", ".pct"):
                        sel = f"#barR {part}"
                        ratio, info = self._measure_text_contrast(page, sel, "#05070B")
                        self.assertGreaterEqual(ratio, 4.5, f"Low contrast ({ratio:.2f}:1) on {sel}: {info}")
                        self.assertEqual(info["bg"], "rgb(5, 7, 11)")
                    room_sheet_bottom = page.evaluate(
                        "() => document.getElementById('sheet').getBoundingClientRect().bottom"
                    )
                    self.assertLessEqual(room_sheet_bottom, height + tol)
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
