#!/usr/bin/env python3
"""Static and Playwright regression tests for Wi-Fi fingerprint SSID wrapping and rem card sizing."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


VIEWPORTS = (
    (320, 568),
    (360, 640),
    (600, 960),
    (960, 600),
    (1280, 800),
)
TEXT_SCALES = ("16px", "32px")

SAMPLE_ATLAS_ROWS = [
    {
        "bssid": "AA:BB:CC:DD:EE:01",
        "oui": "Cisco Systems Inc",
        "ssid": "ATT-FIBER-CORP-ENTERPRISE-5GHZ-NORTHWING",
        "chan": 149,
        "mhz": 5745,
        "rssi": -54,
        "first": 1798144500,
        "last": 1798146300,
        "dwell_s": 1800,
        "hist_n": 42,
        "sight_n": 18,
        "label": "",
    },
    {
        "bssid": "AA:BB:CC:DD:EE:02",
        "oui": "Ubiquiti Networks Inc",
        "ssid": "CORP-ENTERPRISE-WLAN-5GHZ-BLDG04",
        "chan": 36,
        "mhz": 5180,
        "rssi": -61,
        "first": 1798145400,
        "last": 1798146300,
        "dwell_s": 900,
        "hist_n": 19,
        "sight_n": 7,
        "label": "",
    },
    {
        "bssid": "AA:BB:CC:DD:EE:03",
        "oui": "Aruba a Hewlett Packard Enterprise company",
        "ssid": "Corporate Guest Wi-Fi North Wing Building 4",
        "chan": 6,
        "mhz": 2437,
        "rssi": -68,
        "first": 1798146000,
        "last": 1798146300,
        "dwell_s": 300,
        "hist_n": 9,
        "sight_n": 3,
        "label": "",
    },
    {
        "bssid": "AA:BB:CC:DD:EE:04",
        "oui": "Netgear",
        "ssid": "",
        "chan": 11,
        "mhz": 2462,
        "rssi": -74,
        "first": 1798146100,
        "last": 1798146300,
        "dwell_s": 200,
        "hist_n": 5,
        "sight_n": 2,
        "label": "",
    },
    {
        "bssid": "AA:BB:CC:DD:EE:05",
        "oui": "Apple Inc",
        "ssid": "IgnoredRawSsid",
        "chan": 44,
        "mhz": 5220,
        "rssi": -59,
        "first": 1798146150,
        "last": 1798146300,
        "dwell_s": 150,
        "hist_n": 3,
        "sight_n": 1,
        "label": 'Guest "North" \'VIP\' <AP>',
    },
]

EXPECTED_TITLES = [
    "ATT-FIBER-CORP-ENTERPRISE-5GHZ-NORTHWING",
    "CORP-ENTERPRISE-WLAN-5GHZ-BLDG04",
    "Corporate Guest Wi-Fi North Wing Building 4",
    "(hidden ssid)",
    'Guest "North" \'VIP\' <AP>',
]


class TestWifiFingerprintWrappingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        style_m = re.search(r"<style>(.*?)</style>", cls.html, re.DOTALL)
        assert style_m is not None
        cls.css = style_m.group(1)

    def test_fp_card_and_text_wrapping_css_rules(self):
        fp_card_m = re.search(r"(?:^|\n)\.fp-card\{([^}]*)\}", self.css)
        self.assertIsNotNone(fp_card_m, "Expected base .fp-card CSS rule")
        fp_card_body = fp_card_m.group(1)
        self.assertIn("flex:1 1 18.125rem", fp_card_body)
        self.assertIn("min-width:0", fp_card_body)
        self.assertIn("max-width:calc(100% - 8px)", fp_card_body)
        self.assertNotIn("width:290px", fp_card_body)

        fp_id_m = re.search(r"\.fp-card \.fp-id\{([^}]*)\}", self.css)
        self.assertIsNotNone(fp_id_m, "Expected .fp-card .fp-id CSS rule")
        fp_id_body = fp_id_m.group(1)
        self.assertIn("align-items:flex-start", fp_id_body)
        self.assertIn("min-width:0", fp_id_body)
        self.assertIn("max-width:100%", fp_id_body)

        fp_name_m = re.search(r"\.fp-card \.fp-name\{([^}]*)\}", self.css)
        self.assertIsNotNone(fp_name_m, "Expected .fp-card .fp-name CSS rule")
        fp_name_body = fp_name_m.group(1)
        for prop in (
            "white-space:normal",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
            "line-height:1.3",
        ):
            self.assertIn(prop, fp_name_body)
        self.assertNotIn("white-space:nowrap", fp_name_body)
        self.assertNotIn("text-overflow:ellipsis", fp_name_body)

        for sel in (r"\.fp-card \.fp-mac\{([^}]*)\}", r"\.fp-card \.fp-row\{([^}]*)\}"):
            m = re.search(sel, self.css)
            self.assertIsNotNone(m, f"Expected CSS rule matching {sel}")
            self.assertIn("overflow-wrap:break-word", m.group(1))
            self.assertIn("word-wrap:break-word", m.group(1))

    def test_fp_card_mobile_media_rule(self):
        media_idx = self.css.index("@media (max-width:767px){")
        mobile_css = self.css[media_idx:]
        m = re.search(r"\.fp-card\{([^}]*)\}", mobile_css)
        self.assertIsNotNone(m, "Expected .fp-card rule inside @media (max-width:767px)")
        body = m.group(1)
        for prop in ("flex:1 1 100%", "width:100%", "max-width:100%", "margin:0 0 8px 0"):
            self.assertIn(prop, body)

    def test_chrome_56_css_compatibility_on_fp_rules(self):
        fp_rules = re.findall(r"(?:#fpGrid|\.fp-card[^{]*)\{[^}]*\}", self.css)
        self.assertGreaterEqual(len(fp_rules), 6)
        joined = "\n".join(fp_rules)
        self.assertNotIn("display:grid", joined)
        self.assertIsNone(re.search(r"(?:^|[;{])\s*gap\s*:", joined))
        self.assertNotIn("clamp(", joined)

    def test_drawfp_renders_escaped_title_and_is_es5_compatible(self):
        m_draw = re.search(
            r"function _fpErr\(status\)\{.*?function drawFP\(\)\{.*?\.catch\(function\(\)\{if\(!failed\)_fpErr\(0\);\}\);\s*\}",
            self.html,
            re.S,
        )
        self.assertIsNotNone(m_draw, "drawFP() block not found in deck/index.html")
        draw_src = m_draw.group(0)
        self.assertIn('<span class="fp-name" title="\'+esc(nm)+\'">\'+esc(nm)+\'</span>', draw_src)

        acorn = shutil.which("acorn")
        if acorn:
            proc = subprocess.run(
                [acorn, "--ecma5", "--silent"],
                input=draw_src,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"drawFP() is not valid ES5:\n{proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestWifiFingerprintWrappingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "fp-wrapping-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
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
        deck_server.AUTH_TOKEN = cls._orig_token

    def _open_wifi_view(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.route(
            "**/api/atlas",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(SAMPLE_ATLAS_ROWS),
            ),
        )
        page.route(
            "**/api/heatmap",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"channels": [], "buckets": []}),
            ),
        )

        page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                var tab = document.querySelector('#tabs .tab[data-v="wifi"]');
                if (tab) tab.click();
                if (typeof drawFP === 'function') drawFP();
            }"""
        )
        page.wait_for_function(
            "() => document.querySelectorAll('#fpGrid .fp-card').length === 5",
            timeout=10000,
        )
        return ctx, page

    def _measure_fp_cards(self, page):
        return page.evaluate(
            """() => {
                var grid = document.getElementById('fpGrid');
                var gr = grid.getBoundingClientRect();
                var cards = Array.prototype.slice.call(grid.querySelectorAll('.fp-card'));
                var items = cards.map(function(card) {
                    var cr = card.getBoundingClientRect();
                    var nameEl = card.querySelector('.fp-name');
                    var macEl = card.querySelector('.fp-mac');
                    var rowEls = Array.prototype.slice.call(card.querySelectorAll('.fp-row'));
                    var cs = window.getComputedStyle(nameEl);
                    var maxRowOverflow = 0;
                    rowEls.forEach(function(r) {
                        var ov = r.scrollWidth - r.clientWidth;
                        if (ov > maxRowOverflow) maxRowOverflow = ov;
                    });
                    return {
                        text: nameEl.textContent,
                        title: nameEl.getAttribute('title'),
                        nameScrollW: nameEl.scrollWidth,
                        nameClientW: nameEl.clientWidth,
                        nameWhiteSpace: cs.whiteSpace,
                        nameTextOverflow: cs.textOverflow,
                        macOverflow: macEl.scrollWidth - macEl.clientWidth,
                        rowOverflow: maxRowOverflow,
                        cardScrollW: card.scrollWidth,
                        cardClientW: card.clientWidth,
                        cardLeft: cr.left,
                        cardRight: cr.right,
                        cardTop: cr.top,
                        cardWidth: cr.width
                    };
                });
                return {
                    vw: window.innerWidth,
                    docScrollW: document.documentElement.scrollWidth,
                    gridScrollW: grid.scrollWidth,
                    gridClientW: grid.clientWidth,
                    gridRight: gr.right,
                    items: items
                };
            }"""
        )

    def test_zero_truncation_zero_overflow_and_full_titles_across_viewports_and_scales(self):
        for width, height in VIEWPORTS:
            ctx, page = self._open_wifi_view(width, height)
            try:
                for root_px in TEXT_SCALES:
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    with self.subTest(viewport=f"{width}x{height}", scale=root_px):
                        m = self._measure_fp_cards(page)
                        self.assertEqual(len(m["items"]), len(EXPECTED_TITLES))
                        self.assertLessEqual(
                            m["docScrollW"],
                            width + 0.5,
                            f"Document overflowed at {width}x{height} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["gridScrollW"],
                            m["gridClientW"] + 0.5,
                            f"#fpGrid overflowed at {width}x{height} @ {root_px}: {m}",
                        )

                        for idx, (item, expected_title) in enumerate(zip(m["items"], EXPECTED_TITLES)):
                            self.assertEqual(
                                item["title"],
                                expected_title,
                                f"Card {idx} title mismatch at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertEqual(
                                item["text"],
                                expected_title,
                                f"Card {idx} text mismatch at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertEqual(item["nameWhiteSpace"], "normal")
                            self.assertNotEqual(item["nameTextOverflow"], "ellipsis")
                            self.assertLessEqual(
                                item["nameScrollW"],
                                item["nameClientW"] + 0.5,
                                f"Card {idx} .fp-name truncated at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertLessEqual(
                                item["cardScrollW"],
                                item["cardClientW"] + 0.5,
                                f"Card {idx} .fp-card overflowed at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertLessEqual(
                                item["cardRight"],
                                m["gridRight"] + 0.5,
                                f"Card {idx} exceeded #fpGrid right edge at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertLessEqual(
                                item["macOverflow"],
                                0.5,
                                f"Card {idx} .fp-mac overflowed at {width}x{height} @ {root_px}: {item}",
                            )
                            self.assertLessEqual(
                                item["rowOverflow"],
                                0.5,
                                f"Card {idx} .fp-row overflowed at {width}x{height} @ {root_px}: {item}",
                            )

                        # Desktop 1280x800 @ 100% should render multiple cards side-by-side
                        if width == 1280 and root_px == "16px":
                            same_row_top = abs(m["items"][0]["cardTop"] - m["items"][1]["cardTop"]) <= 2
                            self.assertTrue(
                                same_row_top,
                                f"Expected side-by-side cards at 1280x800 @ 100%: {m['items'][:3]}",
                            )
                        # Mobile viewports should stack cards full-width
                        if width <= 360:
                            self.assertGreater(
                                m["items"][1]["cardTop"],
                                m["items"][0]["cardTop"] + 20,
                                f"Expected stacked cards at {width}x{height} @ {root_px}: {m['items'][:2]}",
                            )
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
