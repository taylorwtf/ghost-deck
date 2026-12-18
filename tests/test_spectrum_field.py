#!/usr/bin/env python3
"""Playwright & static verification tests for Spectrum Field fixes in deck/index.html."""

import functools
import http.server
import json
import os
import re
import threading
import time
import unittest

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_mock_field():
    now = int(time.time())
    mins = 1440
    # Active streaks across recent and mid-window minutes ('.' = 46 = no sample, chr(80) = -60 dBm)
    row_lte_746 = "." * 1000 + "P" * 440
    row_lte_1805 = "." * 600 + "V" * 840
    row_lte_1930 = "." * 900 + "R" * 540
    row_wifi_2437 = "." * 200 + "Z" * 1240
    row_wifi_5180 = "." * 500 + "T" * 940
    return {
        "t0": now - mins * 60,
        "t1": now,
        "mins": mins,
        "keys": [
            {
                "k": "c:101",
                "kind": "lte",
                "mhz": 746.0,
                "label": "PCI 101 B13",
                "row": row_lte_746,
            },
            {
                "k": "c:202",
                "kind": "lte",
                "mhz": 1805.0,
                "label": "PCI 202 B3",
                "row": row_lte_1805,
            },
            {
                "k": "c:303",
                "kind": "lte",
                "mhz": 1930.0,
                "label": "PCI 303 B2",
                "row": row_lte_1930,
            },
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "HOME-2G",
                "row": row_wifi_2437,
            },
            {
                "k": "w:aa:bb:cc:dd:ee:02",
                "kind": "wifi",
                "mhz": 5180.0,
                "label": "OFFICE-5G",
                "row": row_wifi_5180,
            },
        ],
        "evts": [
            # Static event (5 hours ago — outside 20-min animated pulse window)
            {"t": now - 300 * 60, "mhz": 2462.0, "kind": "deauth"},
            # Recent event (5 minutes ago — both static FIMG marker + animated ring)
            {"t": now - 5 * 60, "mhz": 1805.0, "kind": "sib_change"},
        ],
        "watch": ["c:202"],
    }


def _make_mock_field_prov():
    return {
        "fix_n": 0,
        "streak": 42,
        "nofix_n": 120,
        "last_fix_ts": None,
        "ring_n": 8,
        "talk_n": 3,
        "alerts_n": 5,
    }


class TestSpectrumFieldStatic(unittest.TestCase):
    def test_spectrum_field_js_is_strict_es5_and_css_avoids_gap(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Check #v-field CSS block has no CSS gap property
        m_css = re.search(
            r"/\* ==== SPECTRUM FIELD / PRESENCE / GRAPH ==== \*/(.*?)#presNow",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m_css)
        css_block = m_css.group(1)
        self.assertNotRegex(css_block, r"(^|[;{\s])gap\s*:")
        self.assertIn(
            "#v-field.on{display:flex;flex-direction:column;overflow:hidden}", css_block
        )
        self.assertIn("#fieldWrap{flex:1 1 0;min-height:0;", css_block)

        # Check Spectrum Field JS block is strict ES5 without ResizeObserver
        m_js = re.search(
            r"/\* ===== SPECTRUM FIELD ===== \*/(.*?)/\* WTF OS 1\.0",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m_js)
        js_block = m_js.group(1)
        self.assertNotRegex(js_block, r"\b(let|const)\b")
        self.assertNotIn("=>", js_block)
        self.assertNotIn("`", js_block)
        self.assertNotIn("ResizeObserver", js_block)


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright is not installed")
class TestSpectrumFieldBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.server_thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_field_page(self, field_data=None):
        field_payload = field_data or _make_mock_field()
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        page.goto(
            f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
        )
        # Dismiss cold-boot splash overlay
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        # Switch to Spectrum Field view
        page.evaluate("setView('field');")
        page.wait_for_function(
            "typeof F !== 'undefined' && F !== null && FIMG !== null"
        )
        page.wait_for_timeout(150)
        return page, errors

    def test_y_axis_labels_lte_hit_testing_events_toggle_and_1to1_sizing(self):
        field_data = _make_mock_field()
        page, errors = self._open_field_page(field_data)
        try:
            # 1. Verify Y-axis time labels & sub-2.4 GHz tick labels drawn by buildField()
            drawn_labels = page.evaluate(
                """() => {
                    var calls = [];
                    var orig = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        calls.push({text: String(text), x: x, y: y});
                        return orig.apply(this, arguments);
                    };
                    try {
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = orig;
                    }
                    return {calls: calls, FW: FW, FH: FH};
                }"""
            )
            fh = drawn_labels["FH"]
            calls = drawn_labels["calls"]
            by_text = {c["text"]: c for c in calls}

            self.assertIn("NOW", by_text)
            self.assertIn("-24H", by_text)
            self.assertEqual(by_text["NOW"]["y"], 30)
            self.assertEqual(by_text["-24H"]["y"], fh - 6)

            time_labels = ["NOW"] + [f"-{h}H" for h in range(2, 26, 2)]
            ys = [by_text[lbl]["y"] for lbl in time_labels]
            for y in ys:
                self.assertGreaterEqual(y, 30)
                self.assertLessEqual(y, fh - 6)
            self.assertEqual(ys, sorted(ys))
            self.assertLess(ys[0], ys[-1])

            # Sub-2.4 GHz frequency ticks
            for tick in ("750", "1805", "1930"):
                self.assertIn(tick, by_text)
                self.assertEqual(by_text[tick]["y"], 15)
            self.assertLess(by_text["750"]["x"], by_text["1805"]["x"])
            self.assertLess(by_text["1805"]["x"], by_text["1930"]["x"])

            # 2. Verify sub-2.4 GHz fX/fInv mapping, clamping, and click hit-testing
            mapping = page.evaluate(
                """() => ({
                    fx500: fX(500),
                    fx746: fX(746),
                    fx1805: fX(1805),
                    fx2400: fX(2400),
                    fx6500: fX(6500),
                    inv746: fInv(fX(746)),
                    inv1805: fInv(fX(1805)),
                    invNeg: fInv(-50),
                    invOver: fInv(FW + 50),
                    FW: FW
                })"""
            )
            self.assertEqual(mapping["fx500"], 0)
            self.assertGreater(mapping["fx746"], 0)
            self.assertGreater(mapping["fx1805"], mapping["fx746"])
            self.assertGreater(mapping["fx2400"], mapping["fx1805"])
            self.assertEqual(mapping["fx6500"], mapping["FW"])
            self.assertAlmostEqual(mapping["inv746"], 746.0, places=3)
            self.assertAlmostEqual(mapping["inv1805"], 1805.0, places=3)
            self.assertEqual(mapping["invNeg"], 700)
            self.assertEqual(mapping["invOver"], 5900)

            # Intercept openDrawer to verify click hit-testing on 746 MHz and 1805 MHz LTE streaks
            page.evaluate(
                "window._opened = []; window.openDrawer = function(k) { window._opened.push(k); };"
            )
            for target_mhz, expected_key, dx_offset in [
                (746.0, "c:101", 0),
                (746.0, "c:101", 4),  # pixel-distance fallback <= 8px
                (1805.0, "c:202", 0),
            ]:
                pt = page.evaluate(
                    """(args) => {
                        var r = document.getElementById('field').getBoundingClientRect();
                        var cx = r.left + (fX(args.mhz) + args.dx) * (r.width / FW);
                        var cy = r.top + fY(1300) * (r.height / FH);
                        return {x: cx, y: cy};
                    }""",
                    {"mhz": target_mhz, "dx": dx_offset},
                )
                page.mouse.click(pt["x"], pt["y"])
                opened = page.evaluate("window._opened[window._opened.length - 1]")
                self.assertEqual(opened, expected_key)

            # 3. Verify EVENTS toggle removes static magenta markers from FIMG and canvas
            evt_pt = page.evaluate(
                """() => {
                    var e = F.evts[0];
                    var ami = (F.t1 - e.t) / 60;
                    return {x: Math.round(fX(e.mhz)), y: Math.round(fY(F.mins - 1 - ami))};
                }"""
            )
            px_on = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            # Magenta marker expected: high R, low G, high B
            self.assertGreater(
                px_on[0], 180, f"Expected magenta event pixel ON, got {px_on}"
            )
            self.assertLess(
                px_on[1], 60, f"Expected magenta event pixel ON, got {px_on}"
            )
            self.assertGreater(
                px_on[2], 90, f"Expected magenta event pixel ON, got {px_on}"
            )

            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_off = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            # Background #05070f = [5, 7, 15, 255]
            self.assertLess(
                px_off[0], 25, f"Expected event pixel removed when OFF, got {px_off}"
            )
            self.assertLess(
                px_off[1], 25, f"Expected event pixel removed when OFF, got {px_off}"
            )
            self.assertLess(
                px_off[2], 35, f"Expected event pixel removed when OFF, got {px_off}"
            )

            # Toggle EVENTS back on and verify restoration
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_restored = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            self.assertGreater(
                px_restored[0],
                180,
                f"Expected magenta event pixel restored, got {px_restored}",
            )

            # 4. Verify 1:1 #field sizing and zero bottom clipping with #tmrail hidden and visible
            def _measure():
                return page.evaluate(
                    """() => {
                        var c = document.getElementById('field');
                        var vf = document.getElementById('v-field');
                        var cr = c.getBoundingClientRect();
                        var vr = vf.getBoundingClientRect();
                        return {
                            cw: c.width, ch: c.height,
                            FW: FW, FH: FH,
                            rw: cr.width, rh: cr.height,
                            cBottom: cr.bottom, vBottom: vr.bottom,
                            tmDisp: getComputedStyle(document.getElementById('tmrail')).display
                        };
                    }"""
                )

            m_hidden = _measure()
            self.assertEqual(m_hidden["tmDisp"], "none")
            self.assertEqual(m_hidden["cw"], m_hidden["FW"])
            self.assertEqual(m_hidden["ch"], m_hidden["FH"])
            self.assertAlmostEqual(m_hidden["rw"], m_hidden["cw"], delta=0.5)
            self.assertAlmostEqual(m_hidden["rh"], m_hidden["ch"], delta=0.5)
            self.assertLessEqual(m_hidden["cBottom"], m_hidden["vBottom"] + 0.5)

            # Open #tmrail via tmSet(60)
            page.evaluate("tmSet(60);")
            page.wait_for_timeout(100)
            m_tm = _measure()
            self.assertEqual(m_tm["tmDisp"], "flex")
            self.assertLess(m_tm["ch"], m_hidden["ch"])
            self.assertEqual(m_tm["cw"], m_tm["FW"])
            self.assertEqual(m_tm["ch"], m_tm["FH"])
            self.assertAlmostEqual(m_tm["rw"], m_tm["cw"], delta=0.5)
            self.assertAlmostEqual(m_tm["rh"], m_tm["ch"], delta=0.5)
            self.assertLessEqual(m_tm["cBottom"], m_tm["vBottom"] + 0.5)

            # tmLive keeps 1:1 sizing and zero clipping
            page.evaluate("tmLive();")
            page.wait_for_timeout(80)
            m_live = _measure()
            self.assertAlmostEqual(m_live["rw"], m_live["cw"], delta=0.5)
            self.assertAlmostEqual(m_live["rh"], m_live["ch"], delta=0.5)
            self.assertLessEqual(m_live["cBottom"], m_live["vBottom"] + 0.5)

            # Guard syncFieldSize() against zero dimensions when #v-field is hidden
            guard = page.evaluate(
                """() => {
                    var prevW = FW, prevH = FH;
                    setView('hud');
                    var res = syncFieldSize();
                    return {res: res, FW: FW, FH: FH, prevW: prevW, prevH: prevH};
                }"""
            )
            self.assertFalse(guard["res"])
            self.assertEqual(guard["FW"], guard["prevW"])
            self.assertEqual(guard["FH"], guard["prevH"])

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
