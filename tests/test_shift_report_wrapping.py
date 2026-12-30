#!/usr/bin/env python3
"""Static and Playwright regression tests for Shift Report (#repB) word breaking and reflow."""

import json
import os
import re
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
    (568, 320),
    (960, 600),
    (1280, 800),
)
TEXT_SCALES = ("16px", "32px")

# 43-character unbroken contact label matching the Playwright audit case
LONG_UNBROKEN_LABEL = "CORP_NORTH_PERIMETER_SENSOR_GATEWAY_ALPHA01"
assert len(LONG_UNBROKEN_LABEL) == 43

SAMPLE_OCC = {
    "wifi_2g": 18,
    "wifi_5g": 27,
    "ble": 41,
    "lte": 6,
    "ism_433": 2,
    "ism_915": 3,
}
SAMPLE_WATCH = {
    "w:aa:bb:cc:dd:ee:01:perimeter_north_gateway_alpha": True,
    "b:11:22:33:44:55:66:east_wing_lobby_beacon_sensor": True,
}
SAMPLE_INS = {
    "contacts": {
        "w:aa:bb:cc:dd:ee:01": {
            "label": LONG_UNBROKEN_LABEL,
            "last_ago": 15,
            "slope": 4.2,
        },
        "b:11:22:33:44:55:66": {
            "label": "EAST_WING_LOBBY_BEACON_02",
            "last_ago": 1200,
            "slope": -3.1,
        },
    },
    "arrivals": ["w:aa:bb:cc:dd:ee:01"],
    "approaching": ["w:aa:bb:cc:dd:ee:01"],
    "receding": ["b:11:22:33:44:55:66"],
}


class TestShiftReportWrappingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        style_m = re.search(r"<style>(.*?)</style>", cls.html, re.DOTALL)
        assert style_m is not None
        cls.css = style_m.group(1)

    def test_repb_css_declares_chrome56_safe_word_breaking(self):
        m = re.search(r"(?:^|\n)#repB\{([^}]*)\}", self.css)
        self.assertIsNotNone(m, "Expected base #repB CSS rule in deck/index.html")
        body = m.group(1)
        for prop in (
            "max-height:820px",
            "overflow-y:auto",
            "max-width:100%",
            "min-width:0",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, body, f"Expected {prop} in #repB CSS rule: {body}")

        # Ensure Chrome 56-incompatible values/functions are absent on #repB
        self.assertNotIn("overflow-wrap:anywhere", body)
        self.assertNotIn("min(", body)
        self.assertNotIn("max(", body)
        self.assertNotIn("clamp(", body)
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:gap|inset)\s*:", body))

    def test_repb_markup_preserves_pre_wrap_and_rem_font_size(self):
        m = re.search(r'<pre\s+id="repB"[^>]*>', self.html)
        self.assertIsNotNone(m, 'Expected <pre id="repB"> markup in deck/index.html')
        tag = m.group(0)
        self.assertIn("white-space:pre-wrap", tag)
        self.assertIn("font-size:0.75rem", tag)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestShiftReportWrappingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "shift-report-wrapping-token-0123456789"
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

    def _open_shift_report(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.route(
            "**/api/meta",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "state": {"wifi": "ok", "ble": "ok", "lte": "ok"},
                        "occ": SAMPLE_OCC,
                        "watch": SAMPLE_WATCH,
                        "watchdog": {"alerts": [{"rule": "NEW_BSSID_BASELINE_DRIFT"}]},
                    }
                ),
            ),
        )
        page.route(
            "**/api/insights*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(SAMPLE_INS),
            ),
        )

        page.goto(f"{self.base_url}/?deck_token={self.token}&boot=0", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#repB", state="attached", timeout=10000)
        page.evaluate(
            """(seed) => {
                var enterBtn = document.getElementById('enterB');
                if (enterBtn && typeof enterBtn.onclick === 'function') {
                    enterBtn.onclick();
                }
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                M = {
                    state: {wifi: 'ok', ble: 'ok', lte: 'ok'},
                    watchdog: {alerts: [{rule: 'NEW_BSSID_BASELINE_DRIFT'}]}
                };
                PRES = 14;
                OCC = seed.occ;
                INS = seed.ins;
                F = {evts: [{rule: 'UNEXPECTED_CHANNEL_SPIKE'}]};
                WATCH = seed.watch;
                openReport();
            }""",
            {"occ": SAMPLE_OCC, "ins": SAMPLE_INS, "watch": SAMPLE_WATCH},
        )
        page.wait_for_function(
            "() => document.getElementById('rep').style.display === 'block' && document.getElementById('repB').textContent.indexOf('SHIFT REPORT') === 0",
            timeout=10000,
        )
        return ctx, page

    def _measure_shift_report(self, page):
        return page.evaluate(
            """() => {
                var rep = document.getElementById('rep');
                var repB = document.getElementById('repB');
                var cs = window.getComputedStyle(repB);
                var repRect = rep.getBoundingClientRect();
                var repBRect = repB.getBoundingClientRect();
                return {
                    vw: window.innerWidth,
                    docScrollW: document.documentElement.scrollWidth,
                    repClientW: rep.clientWidth,
                    repScrollW: rep.scrollWidth,
                    repRight: repRect.right,
                    repBClientW: repB.clientWidth,
                    repBScrollW: repB.scrollWidth,
                    repBRight: repBRect.right,
                    whiteSpace: cs.whiteSpace,
                    overflowWrap: cs.overflowWrap,
                    text: repB.textContent
                };
            }"""
        )

    def test_zero_horizontal_overflow_across_viewports_and_text_scales(self):
        expected_occ_json = json.dumps(SAMPLE_OCC, separators=(",", ":"))
        for width, height in VIEWPORTS:
            ctx, page = self._open_shift_report(width, height)
            try:
                for root_px in TEXT_SCALES:
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    with self.subTest(viewport=f"{width}x{height}", scale=root_px):
                        m = self._measure_shift_report(page)
                        self.assertEqual(m["whiteSpace"], "pre-wrap")
                        self.assertEqual(m["overflowWrap"], "break-word")
                        self.assertGreater(m["repBClientW"], 0)
                        self.assertLessEqual(
                            m["repBScrollW"],
                            m["repBClientW"],
                            f"#repB overflowed horizontally at {width}x{height} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["repScrollW"],
                            m["repClientW"] + 0.5,
                            f"#rep overlay overflowed horizontally at {width}x{height} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["docScrollW"],
                            width + 0.5,
                            f"Document overflowed horizontally at {width}x{height} @ {root_px}: {m}",
                        )
                        # Unbroken tokens must remain intact in textContent (wrapping is visual-only)
                        self.assertIn(LONG_UNBROKEN_LABEL, m["text"])
                        self.assertIn(expected_occ_json, m["text"])
                        for wk in SAMPLE_WATCH:
                            self.assertIn(wk, m["text"])
            finally:
                ctx.close()

    def test_copy_selection_preserves_unbroken_tokens_and_vertical_scroll_works(self):
        ctx, page = self._open_shift_report(320, 568)
        try:
            expected_occ_json = json.dumps(SAMPLE_OCC, separators=(",", ":"))
            selected = page.evaluate(
                """() => {
                    document.getElementById('repCopy').click();
                    return window.getSelection().toString();
                }"""
            )
            self.assertIn(LONG_UNBROKEN_LABEL, selected)
            self.assertIn(expected_occ_json, selected)
            self.assertIn("\n", selected)

            # Verify very long report output still scrolls vertically without horizontal overflow
            scroll_metrics = page.evaluate(
                """() => {
                    var repB = document.getElementById('repB');
                    var lines = [];
                    for (var i = 0; i < 80; i++) {
                        lines.push('LINE_' + i + '_UNBROKEN_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789');
                    }
                    repB.textContent = lines.join('\\n');
                    return {
                        scrollW: repB.scrollWidth,
                        clientW: repB.clientWidth,
                        scrollH: repB.scrollHeight,
                        clientH: repB.clientHeight
                    };
                }"""
            )
            self.assertLessEqual(scroll_metrics["scrollW"], scroll_metrics["clientW"])
            self.assertGreater(scroll_metrics["scrollH"], scroll_metrics["clientH"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
