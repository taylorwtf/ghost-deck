"""Static Chrome 56 CSS guards and Playwright reflow tests for AMap #sheet long names."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


LONG_FRIENDLY_NAME = (
    "LivingRoomMainOverheadArchitecturalCeilingStripControllerUnit_AlphaBetaGammaDelta"
)
FALLBACK_ENTITY_ID = (
    "light.master_bedroom_north_wall_indirect_accent_strip_controller_v2_unbroken_slug"
)
LONG_ROOM_NAME = (
    "PrimaryLivingDiningGalleryConservatoryPavilion_NorthWingSectionZeroOne"
)
LONG_ROOM_LAMP_ENTITY_ID = (
    "light.conservatory_pavilion_overhead_perimeter_linear_cove_fixture_channel_alpha"
)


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
                        "friendly_name": LONG_FRIENDLY_NAME,
                        "brightness": 180,
                        "supported_color_modes": ["color_temp", "hs"],
                        "color_temp_kelvin": 3200,
                        "hs_color": [35, 65],
                    },
                },
                {
                    "entity_id": FALLBACK_ENTITY_ID,
                    "state": "on",
                    "attributes": {
                        "brightness": 210,
                        "supported_color_modes": ["brightness"],
                    },
                },
                {
                    "entity_id": LONG_ROOM_LAMP_ENTITY_ID,
                    "state": "off",
                    "attributes": {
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


class TestAmapSheetReflowStaticGuards(unittest.TestCase):
    def _read_amap_style(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        return js, css

    def test_chrome56_sheet_header_and_lamps_wrapping_rules(self):
        js, css = self._read_amap_style()

        sheet_base = re.search(r"\.amap #sheet\{[^}]*\}", css, re.DOTALL)
        sheet_hd = re.search(r"\.amap #sheet \.hd\{[^}]*\}", css, re.DOTALL)
        sheet_hd_wrap = re.search(
            r"\.amap #sheet \.hd>\*,\.amap #sheet \.hd b,\.amap #sheet \.hd span\{[^}]*\}",
            css,
            re.DOTALL,
        )
        sheet_hd_b = re.search(r"\.amap #sheet \.hd b\{[^}]*\}", css, re.DOTALL)
        sheet_hd_span = re.search(r"\.amap #sheet \.hd span\{[^}]*\}", css, re.DOTALL)
        sheet_lamps = re.search(r"\.amap #sheet \.sheet-lamps\{[^}]*\}", css, re.DOTALL)

        for name, match in (
            (".amap #sheet", sheet_base),
            (".amap #sheet .hd", sheet_hd),
            (".amap #sheet .hd>*,.amap #sheet .hd b,.amap #sheet .hd span", sheet_hd_wrap),
            (".amap #sheet .hd b", sheet_hd_b),
            (".amap #sheet .hd span", sheet_hd_span),
            (".amap #sheet .sheet-lamps", sheet_lamps),
        ):
            self.assertIsNotNone(match, f"Expected CSS rule for {name}")

        # .amap #sheet keeps vertical scroll and adds border-box sizing
        self.assertIn("box-sizing:border-box", sheet_base.group(0))
        self.assertIn("overflow-y:auto", sheet_base.group(0))
        self.assertIn("max-height:96%", sheet_base.group(0))

        # .amap #sheet .hd removes negative right margin and bounds flex width
        self.assertIn("margin:0 0 12px 0", sheet_hd.group(0))
        self.assertNotIn("-12px", sheet_hd.group(0))
        self.assertIn("flex-wrap:wrap", sheet_hd.group(0))
        self.assertIn("min-width:0", sheet_hd.group(0))
        self.assertIn("max-width:100%", sheet_hd.group(0))

        # Header items wrap unbroken tokens cleanly
        for prop in (
            "min-width:0",
            "max-width:100%",
            "box-sizing:border-box",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, sheet_hd_wrap.group(0), f"Missing {prop} in #sheet .hd wrap rule")

        # Room lamp list footer uses .sheet-lamps with wrapping and readable line-height
        for prop in (
            "max-width:100%",
            "box-sizing:border-box",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
            "line-height:1.4",
        ):
            self.assertIn(prop, sheet_lamps.group(0), f"Missing {prop} in .sheet-lamps rule")
        self.assertIn('<div class="sheet-lamps">', js)

        # Chrome 56 CSS guards across all #sheet rules
        all_sheet_rules = re.findall(r"\.amap #sheet[^{]*\{[^}]*\}", css, re.DOTALL)
        self.assertGreaterEqual(len(all_sheet_rules), 6)
        for rule in all_sheet_rules:
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", rule), f"Found gap in {rule}")
            self.assertIsNone(re.search(r"\binset\s*:", rule), f"Found inset in {rule}")
            self.assertIsNone(
                re.search(r"\b(?:min|max|clamp)\s*\(", rule),
                f"Found min/max/clamp in {rule}",
            )
            self.assertIsNone(
                re.search(r"display\s*:\s*(?:inline-)?grid\b", rule),
                f"Found grid in {rule}",
            )
            self.assertNotIn("overflow-wrap:anywhere", rule, f"Found unsupported anywhere in {rule}")
            self.assertNotIn("overflow-x:hidden", rule, f"Avoid hiding overflow instead of wrapping in {rule}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapSheetReflowBrowser(unittest.TestCase):
    VIEWPORTS = (
        (320, 568),
        (360, 640),
        (568, 320),
        (960, 600),
        (1280, 800),
    )
    SCALES = (
        ("100%", "16px"),
        ("200%", "32px"),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sheet_reflow_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-sheet-reflow"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()

        cls.base_url = f"http://127.0.0.1:{cls.deck_srv.server_port}"

        cls.pw = sync_playwright().start()
        chrome_path = "/usr/bin/google-chrome"
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists(chrome_path):
            launch_kwargs["executable_path"] = chrome_path
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.deck_srv.shutdown()
        cls.deck_srv.server_close()
        cls.mock_ha.shutdown()
        cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls.orig_token_file
        deck_server.HA_URL = cls.orig_ha_url
        deck_server.AUTH_TOKEN = cls.orig_auth_token
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_map(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        console_errors = []
        page_errors = []
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_function(
            "() => Boolean(window.amap.core.states && window.amap.core.states['light.living_room_lr1'])"
        )
        page.evaluate(
            """({ fallbackId, longRoomName, longRoomLampId }) => {
                const st = document.createElement('style');
                st.textContent = '.amap, .amap * { transition: none !important; }';
                document.head.appendChild(st);

                const core = window.amap.core;
                const lr1 = core.L.lights.find((l) => l.e === 'light.living_room_lr1');
                const room = (lr1 && core.roomAt(lr1.x, lr1.y)) || core.L.rooms[0];
                if (room && lr1) {
                    room.name = longRoomName;
                    for (const eid of [fallbackId, longRoomLampId]) {
                        const existing = core.L.lights.find((l) => l.e === eid);
                        if (existing) {
                            existing.x = lr1.x;
                            existing.y = lr1.y;
                        } else {
                            core.L.lights.push({ e: eid, x: lr1.x, y: lr1.y });
                        }
                    }
                }
            }""",
            {
                "fallbackId": FALLBACK_ENTITY_ID,
                "longRoomName": LONG_ROOM_NAME,
                "longRoomLampId": LONG_ROOM_LAMP_ENTITY_ID,
            },
        )
        return context, page, console_errors, page_errors

    def _measure_sheet(self, page):
        return page.evaluate(
            """() => {
                const amap = document.querySelector('.amap');
                const sheet = document.getElementById('sheet');
                const hd = sheet.querySelector('.hd');
                const hdB = sheet.querySelector('.hd b');
                const hdSpan = sheet.querySelector('.hd span');
                const lamps = sheet.querySelector('.sheet-lamps');
                const sr = sheet.getBoundingClientRect();
                const scs = getComputedStyle(sheet);

                function measureEl(el) {
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return {
                        text: el.textContent || '',
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                        clientW: el.clientWidth,
                        scrollW: el.scrollWidth,
                        overflowX: cs.overflowX,
                        overflowWrap: cs.overflowWrap,
                        wordBreak: cs.wordBreak,
                    };
                }

                return {
                    vw: window.innerWidth,
                    vh: window.innerHeight,
                    docScrollW: document.documentElement.scrollWidth,
                    amapScrollW: amap.scrollWidth,
                    sheetClientW: sheet.clientWidth,
                    sheetScrollW: sheet.scrollWidth,
                    sheetClientH: sheet.clientHeight,
                    sheetScrollH: sheet.scrollHeight,
                    sheetOverflowY: scs.overflowY,
                    sheetBoxSizing: scs.boxSizing,
                    sheetRect: {
                        left: sr.left,
                        right: sr.right,
                        top: sr.top,
                        bottom: sr.bottom,
                        width: sr.width,
                        height: sr.height,
                    },
                    hd: measureEl(hd),
                    hdB: measureEl(hdB),
                    hdSpan: measureEl(hdSpan),
                    lamps: measureEl(lamps),
                };
            }"""
        )

    def _assert_no_sheet_overflow(self, m, width, height, label):
        tol = 1.0
        self.assertEqual(m["sheetOverflowY"], "auto", f"#sheet lost overflow-y:auto ({label}): {m}")
        self.assertEqual(m["sheetBoxSizing"], "border-box", f"#sheet missing border-box ({label}): {m}")
        self.assertLessEqual(
            m["docScrollW"],
            width + tol,
            f"Document overflowed horizontally ({label}): {m}",
        )
        self.assertLessEqual(
            m["amapScrollW"],
            width + tol,
            f".amap overflowed horizontally ({label}): {m}",
        )
        self.assertLessEqual(
            m["sheetScrollW"],
            m["sheetClientW"] + tol,
            f"#sheet overflowed horizontally ({label}): {m}",
        )
        self.assertLessEqual(
            m["sheetRect"]["right"],
            width + tol,
            f"#sheet right edge outside viewport ({label}): {m}",
        )
        self.assertLessEqual(
            m["sheetRect"]["bottom"],
            height + tol,
            f"#sheet bottom edge outside viewport ({label}): {m}",
        )

        sr = m["sheetRect"]
        for key in ("hdB", "hdSpan", "lamps"):
            el = m[key]
            if el is None:
                continue
            self.assertEqual(
                el["overflowX"],
                "visible",
                f"{key} must wrap rather than clip with overflow-x:hidden ({label}): {el}",
            )
            self.assertLessEqual(
                el["scrollW"],
                el["clientW"] + tol,
                f"{key} text overflowed its own box ({label}): {el}",
            )
            self.assertGreaterEqual(
                el["left"],
                sr["left"] - tol,
                f"{key} clipped left of #sheet ({label}): {el}",
            )
            self.assertLessEqual(
                el["right"],
                sr["right"] + tol,
                f"{key} overflowed right of #sheet ({label}): {el}",
            )
            self.assertLessEqual(
                el["right"],
                width + tol,
                f"{key} overflowed viewport right ({label}): {el}",
            )

    def test_sheet_wraps_long_names_across_viewports_and_scales(self):
        for width, height in self.VIEWPORTS:
            context, page, console_errors, page_errors = self._open_map(width, height)
            try:
                for scale_label, root_px in self.SCALES:
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(30)

                    # 1. Light sheet with long unbroken Home Assistant friendly name
                    with self.subTest(viewport=f"{width}x{height}", scale=scale_label, case="long_friendly_name"):
                        page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
                        page.wait_for_selector("#sheet.show .hd b", timeout=5000)
                        m = self._measure_sheet(page)
                        self.assertIn(LONG_FRIENDLY_NAME, m["hdB"]["text"])
                        self._assert_no_sheet_overflow(m, width, height, f"{width}x{height}@{scale_label}:friendly")

                    # 2. Light sheet with fallback entity slug from nameFor()
                    with self.subTest(viewport=f"{width}x{height}", scale=scale_label, case="fallback_entity_slug"):
                        page.evaluate("(eid) => window.amap.core.openLightSheet(eid)", FALLBACK_ENTITY_ID)
                        page.wait_for_selector("#sheet.show .hd b", timeout=5000)
                        m = self._measure_sheet(page)
                        expected_slug = FALLBACK_ENTITY_ID.split(".", 1)[1]
                        self.assertEqual(m["hdB"]["text"], expected_slug)
                        self._assert_no_sheet_overflow(m, width, height, f"{width}x{height}@{scale_label}:slug")

                        # Verify live syncSheet() update preserves wrapping without overflow
                        page.evaluate("() => window.amap.core.syncSheet()")
                        m_sync = self._measure_sheet(page)
                        self._assert_no_sheet_overflow(m_sync, width, height, f"{width}x{height}@{scale_label}:sync_light")

                    # 3. Room sheet with long unbroken room name and long lamp slugs footer
                    with self.subTest(viewport=f"{width}x{height}", scale=scale_label, case="long_room_sheet"):
                        page.evaluate(
                            """() => {
                                const core = window.amap.core;
                                const lr1 = core.L.lights.find((l) => l.e === 'light.living_room_lr1');
                                const room = (lr1 && core.roomAt(lr1.x, lr1.y)) || core.L.rooms[0];
                                core.openRoomSheet(room.id);
                            }"""
                        )
                        page.wait_for_selector("#sheet.show .sheet-lamps", timeout=5000)
                        m = self._measure_sheet(page)
                        self.assertEqual(m["hdB"]["text"], LONG_ROOM_NAME)
                        self.assertIsNotNone(m["lamps"])
                        self.assertIn(LONG_ROOM_LAMP_ENTITY_ID.split(".", 1)[1], m["lamps"]["text"])
                        self._assert_no_sheet_overflow(m, width, height, f"{width}x{height}@{scale_label}:room")

                        # Verify live syncSheet() update on room sheet
                        page.evaluate("() => window.amap.core.syncSheet()")
                        m_sync = self._measure_sheet(page)
                        self._assert_no_sheet_overflow(m_sync, width, height, f"{width}x{height}@{scale_label}:sync_room")

                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                context.close()


if __name__ == "__main__":
    unittest.main()
