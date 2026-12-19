"""Regression, static, and Playwright tests for 24-hour Spectrum Field fixes:
RSSI encoding/sentinel, 3GPP LTE EARFCN mapping, sub-2.4 GHz axis, event toggle
rebuild, Time Machine rAF guard, 1:1 canvas sizing, and Chrome 56 ES5 syntax.
"""

import functools
import http.server
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


def _create_field_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v INT)")
    conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE events (ts REAL, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY)")
    conn.commit()
    return conn


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_mock_field():
    now = int(time.time())
    mins = 1440
    # Active streaks across recent and mid-window minutes:
    # ' ' = ASCII 32 = no sample, chr(-94 + 143) = '1' (-94 dBm), chr(-60 + 143) = 'S'
    row_lte_746 = " " * 1000 + "S" * 440
    row_lte_1805 = " " * 600 + "Y" * 840
    row_lte_1930 = " " * 900 + "U" * 540
    row_wifi_2437 = " " * 200 + "1" * 1240  # -94 dBm sentinel regression check
    row_wifi_5180 = " " * 500 + "W" * 940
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


class TestEarfcnMhz(unittest.TestCase):
    """3GPP TS 36.101 Table 5.7.3-1 downlink EARFCN -> MHz accuracy across 14 bands."""

    # (band_name, lo, hi, f_low_mhz)
    BANDS = (
        ("B2", 600, 1199, 1930.0),
        ("B3", 1200, 1949, 1805.0),
        ("B4", 1950, 2399, 2110.0),
        ("B5", 2400, 2649, 869.0),
        ("B7", 2750, 3449, 2620.0),
        ("B12", 5010, 5179, 729.0),
        ("B13", 5180, 5279, 746.0),
        ("B17", 5730, 5849, 734.0),
        ("B25", 8040, 8689, 1930.0),
        ("B26", 8690, 9039, 859.0),
        ("B30", 9770, 9869, 2350.0),
        ("B41", 39650, 41589, 2496.0),
        ("B66", 66436, 67335, 2110.0),
        ("B71", 68586, 68935, 617.0),
    )

    def test_all_14_bands_boundaries_and_midpoints(self):
        for name, lo, hi, f_low in self.BANDS:
            mid = (lo + hi) // 2
            for earfcn in (lo, mid, hi):
                expected = round(f_low + 0.1 * (earfcn - lo), 1)
                actual = deck_server.earfcn_mhz(earfcn)
                self.assertEqual(
                    actual,
                    expected,
                    f"{name} EARFCN {earfcn}: expected {expected} MHz, got {actual}",
                )

    def test_out_of_range_and_invalid_inputs_return_none(self):
        invalid = [
            -1,
            0,
            599,
            2650,
            2749,
            3450,
            5009,
            5280,
            9769,
            9870,
            39649,
            41590,
            66435,
            67336,
            68585,
            68936,
            999999,
            None,
            True,
            False,
            "1950",
            "bad",
            1950.5,
            [],
            {},
        ]
        for val in invalid:
            self.assertIsNone(
                deck_server.earfcn_mhz(val),
                f"Expected None for invalid/out-of-range EARFCN {val!r}",
            )


class TestFieldBundleRssiAndLte(unittest.TestCase):
    """End-to-end field_bundle() tests for RSSI round-trip and LTE cell inclusion."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_field_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        deck_server.RFDB = self.orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rssi_round_trip_minus_110_to_minus_30_including_minus_94(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        # Use a fixed minute grid safely inside the 1440-minute window.
        bssid = "aa:bb:cc:dd:ee:94"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid, "SentinelCheckAP", 6, 2437, -94, "WPA2", "Test", now - 7200, now),
        )
        rssi_values = list(range(-110, -29))  # -110..-30 inclusive (81 values)
        # Place each RSSI value in its own minute bucket, leaving gaps for sentinel checks.
        base_ts = now - 60 * 300
        for idx, rssi in enumerate(rssi_values):
            ts = base_ts + idx * 120  # every 2 minutes -> odd minutes remain missing
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + bssid, ts, rssi),
            )
        # Extreme outliers to verify clamping into ASCII 33..126 (never ASCII 32).
        bssid_ext = "aa:bb:cc:dd:ee:ff"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid_ext, "OutlierAP", 36, 5180, -40, "WPA2", "Test", now - 7200, now),
        )
        for idx, rssi in enumerate((-200, -150, -94, 0, 20)):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + bssid_ext, base_ts + idx * 60, rssi),
            )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("w:" + bssid, by_key)
        row = by_key["w:" + bssid]["row"]
        self.assertEqual(len(row), 1440)

        # Missing minutes must be encoded as space (ASCII 32), never '.'.
        self.assertIn(" ", row)
        decoded = [ord(ch) - 143 for ch in row if ord(ch) != 32]
        self.assertEqual(
            len(decoded),
            len(rssi_values),
            "All 81 RSSI samples (-110..-30 dBm including -94) must be preserved",
        )
        self.assertEqual(sorted(decoded), rssi_values)
        self.assertIn(-94, decoded)
        # Specifically verify -94 dBm encodes to ASCII 49 ('1'), not ASCII 32 or 46.
        self.assertEqual(chr(-94 + 143), "1")
        self.assertIn("1", row)

        # Outlier clamping check: all encoded valid samples stay in ASCII 33..126.
        ext_row = by_key["w:" + bssid_ext]["row"]
        ext_codes = [ord(ch) for ch in ext_row if ord(ch) != 32]
        self.assertEqual(len(ext_codes), 5)
        for code in ext_codes:
            self.assertGreaterEqual(code, 33)
            self.assertLessEqual(code, 126)
        self.assertEqual(ext_codes[0], 33)  # -200 clamped to 33
        self.assertEqual(ext_codes[-1], 126)  # +20 clamped to 126

    def test_field_bundle_includes_all_lte_bands_and_skips_unknown(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        cells_payload = [
            {"pci": 10, "earfcn": 68636},  # Band 71 -> 622.0 MHz
            {"pci": 12, "earfcn": 5110},  # Band 12 -> 739.0 MHz
            {"pci": 20, "earfcn": 900},  # Band 2  -> 1960.0 MHz
            {"pci": 41, "earfcn": 40620},  # Band 41 -> 2593.0 MHz
            {"pci": 66, "earfcn": 66786},  # Band 66 -> 2145.0 MHz
            {"pci": 99, "earfcn": 99999},  # Unknown -> skipped
            {"pci": 98, "earfcn": "bad"},  # Non-int -> skipped without raising
        ]
        for step in range(4):
            conn.execute(
                "INSERT INTO cells VALUES (?,?,?)",
                (now - (step + 1) * 120, "READY", json.dumps(cells_payload)),
            )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        expected = {
            "L:10:68636": 622.0,
            "L:12:5110": 739.0,
            "L:20:900": 1960.0,
            "L:41:40620": 2593.0,
            "L:66:66786": 2145.0,
        }
        for key, mhz in expected.items():
            self.assertIn(key, by_key)
            self.assertEqual(by_key[key]["kind"], "lte")
            self.assertAlmostEqual(by_key[key]["mhz"], mhz, places=1)
        self.assertNotIn("L:99:99999", by_key)
        self.assertNotIn("L:98:bad", by_key)


class TestIndexHtmlSpectrumField(unittest.TestCase):
    """Static and ES5 checks for Spectrum Field & Time Machine fixes in deck/index.html."""

    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        start = cls.html.index("/* ===== SPECTRUM FIELD ===== */")
        end = cls.html.index("/* WTF OS 1.0", start)
        cls.field_js = cls.html[start:end]
        tm_start = cls.html.index("function tmSet(")
        tm_end = cls.html.index("function tmLive(", tm_start)
        cls.tm_js = cls.html[tm_start:tm_end]

    def test_rssi_sentinel_is_ascii_32_and_offset_is_143(self):
        self.assertNotIn("charCodeAt(mi)!==46", self.field_js)
        self.assertNotIn("charCodeAt(z)!==46", self.field_js)
        self.assertNotIn("cc===46", self.field_js)
        self.assertNotIn("charCodeAt(mi+1)===46", self.field_js)
        self.assertNotIn("charCodeAt(qq)!==46", self.field_js)
        self.assertNotIn("v=cc-140", self.field_js)

        self.assertIn("charCodeAt(mi)!==32", self.field_js)
        self.assertIn("charCodeAt(z)!==32", self.field_js)
        self.assertIn("cc===32", self.field_js)
        self.assertIn("charCodeAt(mi+1)===32", self.field_js)
        self.assertIn("charCodeAt(qq)!==32", self.field_js)
        self.assertIn("v=cc-143", self.field_js)

    def test_fseg_covers_sub_2400_lte_contiguously_and_uses_fseg_length(self):
        m = re.search(r"var FSEG=(\[\[.*?\]\]);", self.field_js)
        self.assertIsNotNone(m, "FSEG definition not found")
        fseg = json.loads(m.group(1))
        self.assertEqual(fseg[0], [600, 2380, 0, 0.24])
        self.assertEqual(fseg[0][2], 0)
        self.assertAlmostEqual(fseg[-1][3], 1.0)
        for prev, cur in itertools.pairwise(fseg):
            self.assertEqual(prev[1], cur[0], "FSEG MHz ranges must be contiguous")
            self.assertAlmostEqual(
                prev[3], cur[2], msg="FSEG x-fractions must be contiguous"
            )
            self.assertLess(cur[0], cur[1])
            self.assertLess(cur[2], cur[3])

        self.assertIn("i<FSEG.length", self.field_js)
        self.assertIn("m<FSEG[0][0]?0:FW", self.field_js)
        # Verify LTE ticks exist in FT below 2400 MHz.
        ft_match = re.search(r"var FT=\[([^\]]+)\];", self.field_js)
        self.assertIsNotNone(ft_match, "FT tick array not found")
        ticks = [int(tok.strip()) for tok in ft_match.group(1).split(",")]
        self.assertTrue(
            any(t < 1000 for t in ticks), "Expected low-band LTE ticks in FT"
        )
        self.assertTrue(
            any(1700 <= t < 2380 for t in ticks), "Expected mid-band LTE ticks in FT"
        )

    def test_evt_toggle_decoupled_from_build_field(self):
        self.assertRegex(
            self.field_js,
            r'if\(k==="wifi"\|\|k==="lte"\)buildField\(\);',
        )
        self.assertNotRegex(
            self.field_js,
            r'if\(k==="wifi"\|\|k==="lte"\|\|k==="evt"\)buildField\(\);',
        )
        self.assertIn("addEventListener(\"resize\",onFieldResize);", self.field_js)
        self.assertIn("putImageData(FIMG_DATA,0,0)", self.field_js)

    def test_tmset_calls_start_field_loop(self):
        self.assertIn("startFieldLoop()", self.tm_js)
        self.assertNotIn("fieldLoop()", self.tm_js)

    def test_field_loop_dedup_and_visibility_guards(self):
        self.assertIn(
            "function stopFieldLoop(){if(FRAF){cancelAnimationFrame(FRAF);FRAF=0;}}",
            self.field_js,
        )
        self.assertIn(
            'function fieldLoop(){stopFieldLoop();if(VIEW!=="field"||!F||document.hidden){FRAF=0;return;}',
            self.field_js,
        )
        self.assertIn(
            'function startFieldLoop(){if(VIEW==="field"&&F&&!document.hidden&&!FRAF){FOVL_FORCE=true;FRAF=requestAnimationFrame(fieldLoop);}}',
            self.field_js,
        )
        self.assertNotRegex(self.field_js, r"\bFIMG\b")
        self.assertNotIn("FIMG", self.tm_js)
        self.assertNotIn("drawImage", self.field_js)
        self.assertIn("Object.create(null)", self.field_js)
        self.assertIn('<canvas id="fieldOvl" width="1864" height="1010"></canvas>', self.html)
        self.assertIn("pointer-events:none", self.html)
        set_view_start = self.html.index("function setView(")
        set_view_end = self.html.index("function connect(", set_view_start)
        set_view_js = self.html[set_view_start:set_view_end]
        self.assertIn('v!=="field"', set_view_js)
        self.assertIn("stopFieldLoop()", set_view_js)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match, "visibilitychange listener not found")
        vis_js = vis_match.group(0)
        self.assertIn("document.hidden", vis_js)
        self.assertIn("stopFieldLoop()", vis_js)
        self.assertIn('VIEW==="field"', vis_js)
        self.assertIn("startFieldLoop()", vis_js)

    def test_chrome_56_strict_es5_and_css_avoids_gap(self):
        # Check #v-field CSS block has no CSS gap property
        m_css = re.search(
            r"/\* ==== SPECTRUM FIELD / PRESENCE / GRAPH ==== \*/(.*?)#presNow",
            self.html,
            re.DOTALL,
        )
        self.assertIsNotNone(m_css)
        css_block = m_css.group(1)
        self.assertNotRegex(css_block, r"(^|[;{\s])gap\s*:")
        self.assertIn(
            "#v-field.on{display:flex;flex-direction:column;overflow:hidden}", css_block
        )
        self.assertIn("#fieldWrap{flex:1 1 0;min-height:0;", css_block)

        combined = self.tm_js + "\n" + self.field_js
        # Disallow ES6+ constructs and ResizeObserver in edited blocks.
        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
            (r"\bResizeObserver\b", "ResizeObserver"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, combined),
                f"Non-ES5 construct ({label}) found in Spectrum Field / tmSet JS",
            )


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
            "typeof F !== 'undefined' && F !== null && typeof F_WATCH_PTS !== 'undefined'"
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
            for tick in ("700", "880", "1900", "2150"):
                self.assertIn(tick, by_text)
                self.assertEqual(by_text[tick]["y"], 15)
            self.assertLess(by_text["700"]["x"], by_text["880"]["x"])
            self.assertLess(by_text["880"]["x"], by_text["1900"]["x"])
            self.assertLess(by_text["1900"]["x"], by_text["2150"]["x"])

            # 2. Verify sub-2.4 GHz fX/fInv mapping, clamping, and click hit-testing
            mapping = page.evaluate(
                """() => ({
                    fx500: fX(500),
                    fx622: fX(622),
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
            self.assertGreater(mapping["fx622"], 0)
            self.assertGreater(mapping["fx746"], mapping["fx622"])
            self.assertGreater(mapping["fx1805"], mapping["fx746"])
            self.assertGreater(mapping["fx2400"], mapping["fx1805"])
            self.assertEqual(mapping["fx6500"], mapping["FW"])
            self.assertAlmostEqual(mapping["inv746"], 746.0, places=3)
            self.assertAlmostEqual(mapping["inv1805"], 1805.0, places=3)
            self.assertEqual(mapping["invNeg"], 600)
            self.assertEqual(mapping["invOver"], 5900)

            # Intercept openDrawer to verify click hit-testing on LTE and -94 dBm Wi-Fi streaks
            page.evaluate(
                "window._opened = []; window.openDrawer = function(k) { window._opened.push(k); };"
            )
            for target_mhz, expected_key, dx_offset in [
                (746.0, "c:101", 0),
                (746.0, "c:101", 4),  # pixel-distance fallback <= 8px
                (1805.0, "c:202", 0),
                (2437.0, "w:aa:bb:cc:dd:ee:01", 0),  # -94 dBm Wi-Fi streak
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

            # 3. Verify EVENTS toggle removes static magenta markers from #fieldOvl
            evt_pt = page.evaluate(
                """() => {
                    var e = F.evts[0];
                    var ami = (F.t1 - e.t) / 60;
                    return {x: Math.round(fX(e.mhz)), y: Math.round(fY(F.mins - 1 - ami))};
                }"""
            )
            px_on = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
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
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            # Transparent on #fieldOvl = [0, 0, 0, 0]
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
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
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

            # Open #tmrail via tmSet(60) and verify rAF guard across repeated tmSet() calls
            raf_max = page.evaluate(
                """() => {
                    var orig = window.requestAnimationFrame;
                    var pending = 0, maxPending = 0;
                    window.requestAnimationFrame = function(cb) {
                        if (cb === fieldLoop) {
                            pending++;
                            if (pending > maxPending) maxPending = pending;
                        }
                        return orig(function(ts) {
                            if (cb === fieldLoop) pending--;
                            cb(ts);
                        });
                    };
                    try {
                        for (var i = 1; i <= 10; i++) tmSet(i * 6);
                    } finally {
                        window.requestAnimationFrame = orig;
                    }
                    return maxPending;
                }"""
            )
            self.assertLessEqual(raf_max, 1, f"Expected <=1 active fieldLoop rAF, got {raf_max}")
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

    def test_field_loop_single_raf_across_40_tmset_hidden_and_view_switch(self):
        page, errors = self._open_field_page()
        try:
            # Instrument requestAnimationFrame/cancelAnimationFrame to track queued fieldLoop callbacks
            page.evaluate(
                """() => {
                    var origRaf = window.requestAnimationFrame.bind(window);
                    var origCaf = window.cancelAnimationFrame.bind(window);
                    window._rafState = {
                        queued: {},
                        maxQueued: 0,
                        fieldRuns: 0,
                        hidden: false
                    };
                    Object.defineProperty(document, 'hidden', {
                        configurable: true,
                        get: function() { return window._rafState.hidden; }
                    });
                    // Cancel any pre-existing FRAF from initial load and restart under instrumentation
                    stopFieldLoop();
                    window.requestAnimationFrame = function(cb) {
                        var id = origRaf(function(ts) {
                            if (window._rafState.queued[id]) {
                                delete window._rafState.queued[id];
                            }
                            if (cb === fieldLoop) {
                                window._rafState.fieldRuns++;
                            }
                            cb(ts);
                        });
                        if (cb === fieldLoop) {
                            window._rafState.queued[id] = true;
                            var cnt = Object.keys(window._rafState.queued).length;
                            if (cnt > window._rafState.maxQueued) {
                                window._rafState.maxQueued = cnt;
                            }
                        }
                        return id;
                    };
                    window.cancelAnimationFrame = function(id) {
                        if (window._rafState.queued[id]) {
                            delete window._rafState.queued[id];
                        }
                        return origCaf(id);
                    };
                    startFieldLoop();
                }"""
            )

            # 1. Run 40 tmSet calls and verify at most 1 queued fieldLoop callback remains
            after_tmset = page.evaluate(
                """() => {
                    for (var i = 1; i <= 40; i++) {
                        tmSet(i * 6);
                    }
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        maxQueued: window._rafState.maxQueued,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_tmset["queued"], 1)
            self.assertLessEqual(after_tmset["maxQueued"], 1)
            self.assertNotEqual(after_tmset["fraf"], 0)

            # 2. Direct fieldLoop() calls must cancel previous FRAF and never multiply chains
            after_direct = page.evaluate(
                """() => {
                    for (var i = 0; i < 5; i++) {
                        fieldLoop();
                    }
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        maxQueued: window._rafState.maxQueued,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_direct["queued"], 1)
            self.assertLessEqual(after_direct["maxQueued"], 1)
            self.assertNotEqual(after_direct["fraf"], 0)

            # 3. Toggle document.hidden -> true and verify loop stops and stays stopped
            hidden_state = page.evaluate(
                """() => {
                    window._rafState.hidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window._rafState.fieldRuns = 0;
                    tmSet(30);
                    startFieldLoop();
                    fieldLoop();
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        fraf: FRAF,
                        runs: window._rafState.fieldRuns
                    };
                }"""
            )
            self.assertEqual(hidden_state["queued"], 0)
            self.assertEqual(hidden_state["fraf"], 0)
            self.assertEqual(hidden_state["runs"], 0)
            page.wait_for_timeout(120)
            hidden_after_wait = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(hidden_after_wait["queued"], 0)
            self.assertEqual(hidden_after_wait["fraf"], 0)
            self.assertEqual(hidden_after_wait["runs"], 0)

            # 4. Toggle document.hidden -> false and verify loop resumes cleanly
            page.evaluate(
                """() => {
                    window._rafState.hidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(120)
            resumed = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    maxQueued: window._rafState.maxQueued,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(resumed["queued"], 1)
            self.assertLessEqual(resumed["maxQueued"], 1)
            self.assertNotEqual(resumed["fraf"], 0)
            self.assertGreaterEqual(resumed["runs"], 1)

            # 5. Switch away via setView('hud') and verify loop cancels immediately
            after_leave = page.evaluate(
                """() => {
                    setView('hud');
                    window._rafState.fieldRuns = 0;
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_leave["queued"], 0)
            self.assertEqual(after_leave["fraf"], 0)
            page.wait_for_timeout(100)
            self.assertEqual(page.evaluate("window._rafState.fieldRuns"), 0)

            # 6. Switch back via setView('field') and verify single chain resumes
            page.evaluate("setView('field');")
            page.wait_for_timeout(120)
            after_return = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    maxQueued: window._rafState.maxQueued,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(after_return["queued"], 1)
            self.assertLessEqual(after_return["maxQueued"], 1)
            self.assertNotEqual(after_return["fraf"], 0)
            self.assertGreaterEqual(after_return["runs"], 1)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_split_layers_throttling_dirty_clear_precompute_and_tm_veil(self):
        page, errors = self._open_field_page()
        try:
            # 1. Verify #fieldOvl aligns pixel-for-pixel with #field on desktop and has pointer-events:none
            align = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ovl = document.getElementById('fieldOvl');
                    var cr = c.getBoundingClientRect();
                    var or = ovl.getBoundingClientRect();
                    return {
                        cw: c.width, ch: c.height,
                        ow: ovl.width, oh: ovl.height,
                        dx: Math.abs(cr.left - or.left),
                        dy: Math.abs(cr.top - or.top),
                        dw: Math.abs(cr.width - or.width),
                        dh: Math.abs(cr.height - or.height),
                        pe: getComputedStyle(ovl).pointerEvents,
                        watchCount: F_WATCH_PTS.length,
                        recentEvtCount: F_RECENT_EVTS.length,
                        hasFimg: typeof FIMG !== 'undefined'
                    };
                }"""
            )
            self.assertEqual(align["cw"], align["ow"])
            self.assertEqual(align["ch"], align["oh"])
            self.assertLessEqual(align["dx"], 0.5)
            self.assertLessEqual(align["dy"], 0.5)
            self.assertLessEqual(align["dw"], 0.5)
            self.assertLessEqual(align["dh"], 0.5)
            self.assertEqual(align["pe"], "none")
            self.assertEqual(align["watchCount"], 1)
            self.assertEqual(align["recentEvtCount"], 1)
            self.assertFalse(align["hasFimg"])

            # 2. Measure ~650ms of live animation: 0 drawImage, 0 lastMi, <=15fps draws, dirty-rect clears only
            page.evaluate(
                """() => {
                    var ovlCtx = document.getElementById('fieldOvl').getContext('2d');
                    var baseCtx = document.getElementById('field').getContext('2d');
                    window._perf = {
                        drawImages: 0,
                        lastMiCalls: 0,
                        ovlDraws: 0,
                        fullClears: 0,
                        dirtyClears: 0,
                        dirtyArea: 0,
                        baseDraws: 0
                    };
                    window._origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                    CanvasRenderingContext2D.prototype.drawImage = function() {
                        window._perf.drawImages++;
                        return window._origDrawImage.apply(this, arguments);
                    };
                    window._origLastMi = lastMi;
                    lastMi = function(row) {
                        window._perf.lastMiCalls++;
                        return window._origLastMi(row);
                    };
                    window._origOvlClear = ovlCtx.clearRect.bind(ovlCtx);
                    ovlCtx.clearRect = function(x, y, w, h) {
                        if (x === 0 && y === 0 && w === FW && h === FH) {
                            window._perf.fullClears++;
                        } else {
                            window._perf.dirtyClears++;
                            window._perf.dirtyArea += (w * h);
                        }
                        return window._origOvlClear(x, y, w, h);
                    };
                    window._origDrawOvl = drawFieldOverlay;
                    drawFieldOverlay = function(ms) {
                        window._perf.ovlDraws++;
                        return window._origDrawOvl(ms);
                    };
                    window._origBaseFill = baseCtx.fillRect.bind(baseCtx);
                    baseCtx.fillRect = function() {
                        window._perf.baseDraws++;
                        return window._origBaseFill.apply(this, arguments);
                    };
                }"""
            )
            page.wait_for_timeout(650)
            perf = page.evaluate(
                """() => {
                    CanvasRenderingContext2D.prototype.drawImage = window._origDrawImage;
                    lastMi = window._origLastMi;
                    drawFieldOverlay = window._origDrawOvl;
                    var ovlCtx = document.getElementById('fieldOvl').getContext('2d');
                    ovlCtx.clearRect = window._origOvlClear;
                    var baseCtx = document.getElementById('field').getContext('2d');
                    baseCtx.fillRect = window._origBaseFill;
                    return {
                        perf: window._perf,
                        fullArea: FW * FH
                    };
                }"""
            )
            p = perf["perf"]
            self.assertEqual(p["drawImages"], 0, "Expected zero drawImage calls during Field animation")
            self.assertEqual(p["lastMiCalls"], 0, "Expected zero lastMi calls during Field animation")
            self.assertEqual(p["baseDraws"], 0, "Expected zero base #field redraws during animation")
            self.assertGreaterEqual(p["ovlDraws"], 5, f"Expected active overlay draws, got {p['ovlDraws']}")
            self.assertLessEqual(p["ovlDraws"], 12, f"Expected <=15fps (~10 draws in 650ms), got {p['ovlDraws']}")
            self.assertEqual(p["fullClears"], 0, "Expected dirty-rect clears only when TM.on is false")
            self.assertGreater(p["dirtyClears"], 0)
            avg_dirty = p["dirtyArea"] / max(1, p["ovlDraws"])
            self.assertLess(avg_dirty, perf["fullArea"] * 0.10)

            # 3. Toggling WATCH clears watch ring on #fieldOvl without rebuilding #field
            page.evaluate(
                """() => {
                    window._buildCount = 0;
                    window._origBuild = buildField;
                    buildField = function() {
                        window._buildCount++;
                        return window._origBuild();
                    };
                }"""
            )
            page.click('#fbar .tb[data-l="watch"]')
            page.wait_for_timeout(120)
            watch_off = page.evaluate(
                """() => {
                    buildField = window._origBuild;
                    var wp = F_WATCH_PTS[0];
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
                    var x0 = Math.max(0, Math.floor(wp.x - 14));
                    var y0 = Math.max(3, Math.floor(wp.y - 14));
                    var img = ctx.getImageData(x0, y0, 28, 25).data;
                    var cyanPx = 0;
                    for (var i = 0; i < img.length; i += 4) {
                        if (img[i + 3] > 20 && img[i + 1] > 140 && img[i + 2] > 140 && img[i] < 100) cyanPx++;
                    }
                    return {buildCount: window._buildCount, cyanPx: cyanPx};
                }"""
            )
            self.assertEqual(watch_off["buildCount"], 0, "WATCH toggle should not rebuild static #field")
            self.assertEqual(watch_off["cyanPx"], 0, "WATCH off must leave zero ghost cyan ring pixels")

            # Toggle WATCH back on and verify ring returns
            page.click('#fbar .tb[data-l="watch"]')
            page.wait_for_timeout(120)
            watch_on_px = page.evaluate(
                """() => {
                    var wp = F_WATCH_PTS[0];
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
                    var x0 = Math.max(0, Math.floor(wp.x - 14));
                    var y0 = Math.max(3, Math.floor(wp.y - 14));
                    var img = ctx.getImageData(x0, y0, 28, 25).data;
                    var cyanPx = 0;
                    for (var i = 0; i < img.length; i += 4) {
                        if (img[i + 3] > 20 && img[i + 1] > 140 && img[i + 2] > 140 && img[i] < 100) cyanPx++;
                    }
                    return cyanPx;
                }"""
            )
            self.assertGreater(watch_on_px, 0, "WATCH on must render cyan ring pixels on #fieldOvl")

            # 4. Time Machine replay draws cyan line + dark veil on #fieldOvl and tmLive clears it cleanly
            page.evaluate("tmSet(360);")
            page.wait_for_timeout(120)
            tm_px = page.evaluate(
                """() => {
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
                    var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                    var linePx = Array.from(ctx.getImageData(10, Math.floor(ty + 1), 1, 1).data);
                    var veilPx = Array.from(ctx.getImageData(10, Math.min(FH - 5, Math.floor(ty + 20)), 1, 1).data);
                    return {ty: Math.floor(ty), linePx: linePx, veilPx: veilPx};
                }"""
            )
            self.assertGreater(tm_px["linePx"][3], 180, f"Expected cyan TM line on #fieldOvl, got {tm_px['linePx']}")
            self.assertGreater(tm_px["linePx"][1], 150)
            self.assertGreater(tm_px["veilPx"][3], 150, f"Expected dark TM veil on #fieldOvl, got {tm_px['veilPx']}")

            page.evaluate("tmLive();")
            page.wait_for_timeout(120)
            live_px = page.evaluate(
                """(ty) => {
                    var ctx = document.getElementById('fieldOvl').getContext('2d');
                    return Array.from(ctx.getImageData(10, Math.min(FH - 5, ty + 20), 1, 1).data);
                }""",
                tm_px["ty"],
            )
            self.assertEqual(live_px[3], 0, f"Expected transparent #fieldOvl after tmLive(), got {live_px}")

            # 5. Narrow viewport (<1280px): #fieldOvl aligns pixel-for-pixel with #field
            page.set_viewport_size({"width": 800, "height": 1280})
            page.wait_for_timeout(280)
            narrow = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ovl = document.getElementById('fieldOvl');
                    var cr = c.getBoundingClientRect();
                    var or = ovl.getBoundingClientRect();
                    return {
                        cw: c.width, ch: c.height,
                        ow: ovl.width, oh: ovl.height,
                        dx: Math.abs(cr.left - or.left),
                        dy: Math.abs(cr.top - or.top),
                        dw: Math.abs(cr.width - or.width),
                        dh: Math.abs(cr.height - or.height)
                    };
                }"""
            )
            self.assertEqual(narrow["cw"], narrow["ow"])
            self.assertEqual(narrow["ch"], narrow["oh"])
            self.assertLessEqual(narrow["dx"], 0.5)
            self.assertLessEqual(narrow["dy"], 0.5)
            self.assertLessEqual(narrow["dw"], 0.5)
            self.assertLessEqual(narrow["dh"], 0.5)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_imagedata_reuse_zero_fillrect_evt_decouple_and_debounced_resize(self):
        field_data = _make_mock_field()
        page, errors = self._open_field_page(field_data)
        try:
            # 1. Zero fillRect() calls, zero fColor() calls, and zero canvas/ImageData
            #    reallocations when rebuilding with unchanged FW and FH.
            rebuild_audit = page.evaluate(
                """() => {
                    var fillRectCalls = 0;
                    var fColorCalls = 0;
                    var createCanvasCalls = 0;
                    var createImageDataCalls = 0;
                    var putImageDataCalls = 0;
                    var prevData = FIMG_DATA;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origCreateImageData = CanvasRenderingContext2D.prototype.createImageData;
                    var origPutImageData = CanvasRenderingContext2D.prototype.putImageData;
                    var origCreateEl = document.createElement;
                    var origFColor = window.fColor;
                    CanvasRenderingContext2D.prototype.fillRect = function() {
                        fillRectCalls++;
                        return origFillRect.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.createImageData = function() {
                        createImageDataCalls++;
                        return origCreateImageData.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.putImageData = function() {
                        putImageDataCalls++;
                        return origPutImageData.apply(this, arguments);
                    };
                    document.createElement = function(tag) {
                        if (String(tag).toLowerCase() === 'canvas') createCanvasCalls++;
                        return origCreateEl.apply(this, arguments);
                    };
                    window.fColor = function() {
                        fColorCalls++;
                        return origFColor.apply(this, arguments);
                    };
                    try {
                        buildField();
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.createImageData = origCreateImageData;
                        CanvasRenderingContext2D.prototype.putImageData = origPutImageData;
                        document.createElement = origCreateEl;
                        window.fColor = origFColor;
                    }
                    // Also verify fPack() matches Uint8ClampedArray RGBA bytes
                    var testBuf = new ArrayBuffer(4);
                    new Uint32Array(testBuf)[0] = fPack(12, 34, 56, 255);
                    var bytes = Array.from(new Uint8ClampedArray(testBuf));
                    return {
                        fillRectCalls: fillRectCalls,
                        fColorCalls: fColorCalls,
                        createCanvasCalls: createCanvasCalls,
                        createImageDataCalls: createImageDataCalls,
                        putImageDataCalls: putImageDataCalls,
                        hasFimg: typeof FIMG !== 'undefined',
                        sameData: FIMG_DATA === prevData,
                        packBytes: bytes
                    };
                }"""
            )
            self.assertEqual(rebuild_audit["fillRectCalls"], 0)
            self.assertEqual(rebuild_audit["fColorCalls"], 0)
            self.assertEqual(rebuild_audit["createCanvasCalls"], 0)
            self.assertEqual(rebuild_audit["createImageDataCalls"], 0)
            self.assertEqual(rebuild_audit["putImageDataCalls"], 2)
            self.assertFalse(rebuild_audit["hasFimg"])
            self.assertTrue(rebuild_audit["sameData"])
            self.assertEqual(rebuild_audit["packBytes"], [12, 34, 56, 255])

            # 2. Clicking EVENTS toggles FL.evt and updates canvas without calling buildField(),
            #    while clicking WIFI still invokes buildField().
            page.evaluate(
                """() => {
                    window._bfCalls = 0;
                    var orig = window.buildField;
                    window.buildField = function() {
                        window._bfCalls++;
                        return orig.apply(this, arguments);
                    };
                }"""
            )
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("window._bfCalls"), 0)
            self.assertEqual(page.evaluate("FL.evt"), 0)

            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("window._bfCalls"), 0)
            self.assertEqual(page.evaluate("FL.evt"), 1)

            page.click('#fbar .tb[data-l="wifi"]')
            page.wait_for_timeout(50)
            self.assertEqual(page.evaluate("window._bfCalls"), 1)
            page.click('#fbar .tb[data-l="wifi"]')
            page.wait_for_timeout(50)
            self.assertEqual(page.evaluate("window._bfCalls"), 2)

            # 3. Firing 5 rapid viewport resizes invokes buildField() once after 150ms debounce.
            page.evaluate("window._bfCalls = 0;")
            for w, h in [(1800, 1100), (1700, 1050), (1600, 1000), (1500, 950), (1440, 900)]:
                page.set_viewport_size({"width": w, "height": h})
                page.wait_for_timeout(20)
            page.wait_for_timeout(300)
            self.assertEqual(page.evaluate("window._bfCalls"), 1)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
