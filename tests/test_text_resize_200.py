#!/usr/bin/env python3
"""Static and Playwright verification for WCAG 2.2 SC 1.4.4 (200% text resize) in deck/index.html."""

import functools
import json
import os
import re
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

ALL_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")
SAMPLED_SELECTORS = (
    "body",
    "#word",
    ".eb-c",
    ".rb-item",
    "#clock",
    ".tab .nav-lbl",
    ".op-row",
    "#foot",
)
EXPECTED_BUS_LABELS = ("LTE", "WI-FI", "BLE", "GNSS", "SDR", "LINK")


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_stub_payloads():
    now_s = int(time.time())
    mins = 1440
    row_chars = ["."] * mins
    for idx in range(mins - 120, mins):
        row_chars[idx] = chr(140 - 48)
    row_str = "".join(row_chars)

    stage2 = {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": 3,
            "lte_cells": [{"pci": 101, "rsrp": -84, "earfcn": 5230, "band": "B13"}],
        },
        "watchdog": {
            "alerts": [
                {
                    "ts": now_s - 20,
                    "sev": "HIGH",
                    "rule": "NEW_AP_STRONG",
                    "msg": "Strong unseen AP CORP-AP-01 on ch 6 (-48 dBm)",
                },
                {
                    "ts": now_s - 120,
                    "sev": "INFO",
                    "rule": "LTE_HANDOVER",
                    "msg": "Serving cell locked PCI 101 RSRP -84 dBm",
                },
            ]
        },
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP-AP-01",
                "rssi": -48,
                "mhz": 2437,
                "chan": 6,
                "cipher": "WPA2",
                "first": now_s - 3600,
                "last": now_s - 2,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "LAB-5G-UPLINK",
                "rssi": -56,
                "mhz": 5180,
                "chan": 36,
                "cipher": "WPA3",
                "first": now_s - 1800,
                "last": now_s - 4,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:03",
                "ssid": "GUEST-NET",
                "rssi": -71,
                "mhz": 2412,
                "chan": 1,
                "cipher": "OPEN",
                "first": now_s - 900,
                "last": now_s - 8,
            },
        ],
        "ring": ["ring_001.bin", "ring_002.bin"],
        "mib": None,
        "paging": None,
        "phy": {"rssi": -82, "diag_kb": 144},
        "ha_ts": now_s - 5,
        "cells_n": 1,
        "gnss_n": 1,
        "estate": {
            "batt": 84,
            "usb": "ON",
            "daem_ok": 9,
            "daem_tot": 9,
            "rfdb_mb": 14,
            "alerts": 2,
            "uptime_s": 3120,
            "mac": "OK",
        },
    }
    field = {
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
    prov = {
        "fix_n": 42,
        "nofix_n": 0,
        "last_fix_ts": now_s - 5,
        "last_lat": 37.7749,
        "last_lon": -122.4194,
        "wifi_n": 128,
        "lte_n": 14,
        "evt_n": 6,
        "ring_n": 3,
    }
    insights = {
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
            },
            "wifi:aa:bb:cc:dd:ee:02": {
                "label": "LAB-5G-UPLINK",
                "kind": "wifi",
                "close": -56,
                "last_ago": 5,
                "dwell_h": 1.2,
                "slope": -0.2,
                "mhz": 5180,
                "bssid": "aa:bb:cc:dd:ee:02",
            },
        }
    }
    return stage2, field, prov, insights


def _install_api_stubs(page):
    stage2, field, prov, insights = _make_stub_payloads()

    def handle_route(route):
        url = route.request.url
        if "/api/field_prov" in url:
            body = json.dumps(prov)
        elif "/api/field" in url:
            body = json.dumps(field)
        elif "/api/stage2" in url:
            body = json.dumps(stage2)
        elif "/api/wifi" in url:
            body = json.dumps(stage2["wifi"])
        elif "/api/insights" in url:
            body = json.dumps(insights)
        elif "/api/hists" in url:
            body = json.dumps({"wifi:aa:bb:cc:dd:ee:01": [[int(time.time()) - 60, -48]]})
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)


class TestRemTokensStaticGuardrails(unittest.TestCase):
    def setUp(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            self.html = fh.read()
        self.css = self.html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.markup = self.html.split("</style>", 1)[1].split("<script>", 1)[0]

    def test_zero_px_font_sizes_and_rem_tokens_defined(self):
        self.assertIn("html{font-size:100%}", self.css)
        self.assertRegex(self.css, r"--fs-root\s*:\s*0\.875rem\b")
        self.assertRegex(self.css, r"--fs-sm\s*:\s*0\.625rem\b")
        px_in_css = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?px", self.css)
        self.assertEqual(px_in_css, [], f"Found remaining px font-size in <style>: {px_in_css}")
        px_in_markup = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?px", self.markup)
        self.assertEqual(px_in_markup, [], f"Found remaining px font-size in markup: {px_in_markup}")

    def test_chrome56_safe_css_guardrails(self):
        forbidden = (
            (r"\bdisplay\s*:\s*grid\b", "CSS Grid"),
            (r"\bdisplay\s*:\s*contents\b", "display: contents"),
            (r"(?<![a-zA-Z-])gap\s*:", "CSS gap"),
            (r"\bclamp\s*\(", "CSS clamp()"),
            (r"(?<![a-zA-Z-])min\s*\(", "CSS min()"),
            (r"(?<![a-zA-Z-])max\s*\(", "CSS max()"),
            (r"\b(?:linear|radial|conic)-gradient\s*\(", "CSS gradient"),
        )
        for pattern, label in forbidden:
            self.assertIsNone(
                re.search(pattern, self.css),
                f"Forbidden Chrome 56 CSS primitive found ({label})",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestTextResize200Desktop(unittest.TestCase):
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
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _open_hud(self, width=1280, height=800):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
            }"""
        )
        page.wait_for_selector("#ribbon .rb-item", timeout=8000)
        page.wait_for_timeout(150)
        return ctx, page

    def _switch_view(self, page, view_name):
        page.evaluate(
            """(v) => {
                var tab = document.querySelector('#tabs .tab[data-v="' + v + '"]');
                if (tab) tab.click();
            }""",
            view_name,
        )
        page.wait_for_timeout(150)

    def test_100_percent_preserves_single_screen_desktop_proportions(self):
        ctx, page = self._open_hud(1280, 800)
        try:
            m = page.evaluate(
                """() => {
                    var top = document.getElementById('top').getBoundingClientRect();
                    var stage = document.getElementById('stage').getBoundingClientRect();
                    var ribbon = document.getElementById('ribbon').getBoundingClientRect();
                    var clock = document.getElementById('clockbox').getBoundingClientRect();
                    var tabs = document.getElementById('tabs').getBoundingClientRect();
                    return {
                        docScrollW: document.documentElement.scrollWidth,
                        stageH: stage.height,
                        topH: top.height,
                        ribbonW: ribbon.width,
                        clockRight: clock.right,
                        tabsW: tabs.width
                    };
                }"""
            )
            self.assertLessEqual(m["docScrollW"], 1281, f"Horizontal overflow at 100%: {m}")
            self.assertLessEqual(m["stageH"], 801, f"#stage grew beyond 100vh at 100%: {m}")
            self.assertLessEqual(m["topH"], 96, f"#top taller than expected at 100%: {m}")
            self.assertGreater(m["ribbonW"], 200, f"#ribbon too narrow at 100%: {m}")
            self.assertLessEqual(m["clockRight"], 1281, f"#clockbox clipped right at 100%: {m}")
            self.assertAlmostEqual(m["tabsW"], 68, delta=4)
        finally:
            ctx.close()

    def test_200_percent_doubles_font_sizes_and_prevents_clipping_across_all_views(self):
        ctx, page = self._open_hud(1280, 800)
        try:
            # Measure baseline 100% font sizes
            fs_100 = page.evaluate(
                """(sels) => {
                    var out = {};
                    for (var i = 0; i < sels.length; i++) {
                        var el = document.querySelector(sels[i]);
                        out[sels[i]] = el ? parseFloat(getComputedStyle(el).fontSize) : null;
                    }
                    return out;
                }""",
                list(SAMPLED_SELECTORS),
            )

            # Scale root font size to 200%
            page.add_style_tag(content="html { font-size: 200% !important; }")
            page.wait_for_timeout(200)

            fs_200 = page.evaluate(
                """(sels) => {
                    var out = {};
                    for (var i = 0; i < sels.length; i++) {
                        var el = document.querySelector(sels[i]);
                        out[sels[i]] = el ? parseFloat(getComputedStyle(el).fontSize) : null;
                    }
                    return out;
                }""",
                list(SAMPLED_SELECTORS),
            )

            for sel in SAMPLED_SELECTORS:
                with self.subTest(selector=sel):
                    self.assertIsNotNone(fs_100[sel], f"Selector {sel} missing at 100%")
                    self.assertIsNotNone(fs_200[sel], f"Selector {sel} missing at 200%")
                    ratio = fs_200[sel] / fs_100[sel]
                    self.assertAlmostEqual(
                        ratio,
                        2.0,
                        delta=0.05,
                        msg=f"{sel} did not scale 2x: 100%={fs_100[sel]}px, 200%={fs_200[sel]}px",
                    )

            # Check #ribbon, #clockbox, #estateBar, #opDock, #opGenBtn, #conWrap, #alrMod, #foot
            hud_metrics = page.evaluate(
                """() => {
                    var vw = window.innerWidth;
                    function rectOf(sel) {
                        var el = document.querySelector(sel);
                        if (!el) return null;
                        var r = el.getBoundingClientRect();
                        return {
                            left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                            width: r.width, height: r.height,
                            scrollW: el.scrollWidth, clientW: el.clientWidth,
                            scrollH: el.scrollHeight, clientH: el.clientHeight
                        };
                    }
                    var rbItems = [];
                    var nodes = document.querySelectorAll('#ribbon .rb-item');
                    for (var i = 0; i < nodes.length; i++) {
                        var nr = nodes[i].getBoundingClientRect();
                        rbItems.push({
                            text: nodes[i].textContent.trim(),
                            width: nr.width,
                            height: nr.height,
                            left: nr.left,
                            right: nr.right
                        });
                    }
                    var opRows = [];
                    var orNodes = document.querySelectorAll('#opBio .op-row');
                    for (var j = 0; j < orNodes.length; j++) {
                        var orr = orNodes[j].getBoundingClientRect();
                        opRows.push({top: orr.top, bottom: orr.bottom, right: orr.right});
                    }
                    return {
                        vw: vw,
                        docScrollW: document.documentElement.scrollWidth,
                        ribbon: rectOf('#ribbon'),
                        rbItems: rbItems,
                        clockbox: rectOf('#clockbox'),
                        estateBar: rectOf('#estateBar'),
                        opDock: rectOf('#opDock'),
                        opGenBtn: rectOf('#opGenBtn'),
                        opRows: opRows,
                        conWrap: rectOf('#conWrap'),
                        alrMod: rectOf('#alrMod'),
                        foot: rectOf('#foot'),
                        tabs: rectOf('#tabs')
                    };
                }"""
            )

            self.assertLessEqual(hud_metrics["docScrollW"], 1281, f"Horizontal overflow at 200%: {hud_metrics}")
            self.assertGreater(hud_metrics["ribbon"]["width"], 200, f"#ribbon collapsed: {hud_metrics['ribbon']}")
            self.assertEqual(len(hud_metrics["rbItems"]), 6, f"Expected 6 bus items, got: {hud_metrics['rbItems']}")
            all_bus_text = " ".join(item["text"] for item in hud_metrics["rbItems"])
            for lbl in EXPECTED_BUS_LABELS:
                self.assertIn(lbl, all_bus_text, f"Missing bus label {lbl} in {all_bus_text}")
            for item in hud_metrics["rbItems"]:
                self.assertGreater(item["width"], 30, f"Bus item collapsed: {item}")
                self.assertLessEqual(item["right"], 1281, f"Bus item clipped right: {item}")

            for region in ("clockbox", "estateBar", "opDock", "opGenBtn", "conWrap", "alrMod", "foot"):
                r = hud_metrics[region]
                self.assertIsNotNone(r, f"Missing {region}")
                self.assertGreater(r["width"], 0, f"{region} has zero width")
                self.assertGreater(r["height"], 0, f"{region} has zero height")
                self.assertGreaterEqual(r["left"], -1, f"{region} clipped left: {r}")
                self.assertLessEqual(r["right"], 1281, f"{region} clipped right: {r}")

            self.assertGreaterEqual(hud_metrics["clockbox"]["top"], -1, f"#clockbox clipped top: {hud_metrics['clockbox']}")
            self.assertLessEqual(
                hud_metrics["opGenBtn"]["right"],
                hud_metrics["opDock"]["right"] + 1,
                f"#opGenBtn clipped outside #opDock: {hud_metrics['opGenBtn']} vs {hud_metrics['opDock']}",
            )
            for row in hud_metrics["opRows"]:
                self.assertLessEqual(
                    row["bottom"],
                    hud_metrics["opDock"]["bottom"] + 1,
                    f".op-row clipped below #opDock: {row} vs {hud_metrics['opDock']}",
                )

            # Switch through all 9 views and check zero horizontal overflow, v-wifi cells, and v-field
            for view_name in ALL_VIEWS:
                with self.subTest(view=view_name):
                    self._switch_view(page, view_name)
                    vm = page.evaluate(
                        """(v) => {
                            var out = {
                                docScrollW: document.documentElement.scrollWidth,
                                vw: window.innerWidth
                            };
                            if (v === 'wifi') {
                                var cells = document.querySelectorAll('#v-wifi .row .rd, #v-wifi .row .ro, #v-wifi .row .rc');
                                out.wifiCellOverflows = [];
                                for (var i = 0; i < cells.length; i++) {
                                    var c = cells[i];
                                    if (c.scrollWidth > c.clientWidth + 2) {
                                        out.wifiCellOverflows.push({
                                            cls: c.className,
                                            text: c.textContent.trim(),
                                            sw: c.scrollWidth,
                                            cw: c.clientWidth
                                        });
                                    }
                                }
                                var ts = document.querySelector('#v-wifi .tbl-scroll');
                                var tsr = ts.getBoundingClientRect();
                                out.wifiTblRight = tsr.right;
                            }
                            if (v === 'field') {
                                var vf = document.getElementById('v-field').getBoundingClientRect();
                                var fw = document.getElementById('fieldWrap').getBoundingClientRect();
                                var fc = document.getElementById('field').getBoundingClientRect();
                                var fb = document.getElementById('fbar').getBoundingClientRect();
                                out.field = {
                                    vfBot: vf.bottom,
                                    fwH: fw.height,
                                    fcBot: fc.bottom,
                                    fbRight: fb.right
                                };
                            }
                            return out;
                        }""",
                        view_name,
                    )
                    self.assertLessEqual(
                        vm["docScrollW"],
                        1281,
                        f"Horizontal overflow at 200% on v-{view_name}: {vm}",
                    )
                    if view_name == "wifi":
                        self.assertEqual(
                            vm["wifiCellOverflows"],
                            [],
                            f"Clipped table cells in v-wifi at 200%: {vm['wifiCellOverflows']}",
                        )
                        self.assertLessEqual(vm["wifiTblRight"], 1281)
                    if view_name == "field":
                        self.assertGreater(vm["field"]["fwH"], 200, f"#fieldWrap too short: {vm['field']}")
                        self.assertLessEqual(
                            vm["field"]["fcBot"],
                            vm["field"]["vfBot"] + 2,
                            f"#field clipped vertically: {vm['field']}",
                        )
                        self.assertLessEqual(vm["field"]["fbRight"], 1281)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
