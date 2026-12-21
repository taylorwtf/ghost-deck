"""Static Chrome 56 CSS guards and Playwright reflow/target-size tests for /map/ header."""

import json
import math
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
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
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


class TestMapHeaderReflowStaticGuards(unittest.TestCase):
    def _read_amap_style(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        # Normalize JS template interpolations like ${P.dim} so rule bodies can be matched cleanly.
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        return js, css

    def test_chrome56_no_display_contents_and_no_header_gap(self):
        js, css = self._read_amap_style()

        self.assertNotIn("display:contents", js)
        self.assertIn('<span id="sceneBtns"></span>', js)
        self.assertIn(".amap #sceneBtns{display:inline-flex;flex-wrap:wrap;", css)

        header_selectors = (
            r"\.amap header\{[^}]*\}",
            r"\.amap \.brand\{[^}]*\}",
            r"\.amap \.chips\{[^}]*\}",
            r"\.amap button\{[^}]*\}",
            r"\.amap button\.scene\{[^}]*\}",
            r"\.amap \.hermes\{[^}]*\}",
            r"\.amap #sceneBtns\{[^}]*\}",
        )
        for pat in header_selectors:
            match = re.search(pat, css, re.DOTALL)
            self.assertIsNotNone(match, f"Expected CSS rule matching {pat}")
            rule = match.group(0)
            self.assertIsNone(
                re.search(r"(?<![a-zA-Z-])gap\s*:", rule),
                f"Header rule must not rely on flex gap in Chrome 56: {rule}",
            )

        self.assertIn("flex-wrap:wrap", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))
        self.assertIn("min-height:56px", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))
        self.assertIn("height:auto", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))

        chips_rule = re.search(r"\.amap \.chips\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("flex-wrap:wrap", chips_rule)
        self.assertIn("white-space:normal", chips_rule)
        self.assertIn("overflow:visible", chips_rule)
        self.assertIn("min-width:0", chips_rule)

        icon_rule = re.search(r"\.amap button\.icon\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("min-width:44px", icon_rule)
        self.assertIn("min-height:44px", icon_rule)
        self.assertIn("flex-shrink:0", icon_rule)

        btn_rule = re.search(r"\.amap button\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("flex-shrink:0", btn_rule)

        self.assertIn("@media (max-width:720px)", css)
        self.assertIn("overflow-y:auto", css)
        self.assertIn("min-height:260px", css)

    def test_map_shell_contains_chrome56_header_margin_shims(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        for snippet in (
            ".amap header>*{margin:3px 10px 3px 0}",
            ".amap #sceneBtns>button{margin:3px 10px 3px 0}",
            ".amap .chips>span{margin:2px 18px 2px 0}",
            ".amap button>*+*{margin-left:7px}",
            ".amap .hermes>*+*{margin-left:8px}",
            "--ui-border-default:#627394",
            "--ui-border-hover:#8aa0c8",
            "--ui-border-active:#2dccd3",
        ):
            self.assertIn(snippet, html)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestMapHeaderReflowBrowser(unittest.TestCase):
    VIEWPORTS = (
        (320, 568),
        (320, 800),
        (640, 480),
        (1280, 800),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_reflow_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-header-reflow"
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
        page.wait_for_selector(".amap header #bHome")
        # Reveal #bGear (shown when bridge.canSettings is true) so both icon buttons are verified
        page.evaluate("() => { const g = document.getElementById('bGear'); if (g) g.classList.remove('hide'); }")
        return context, page, console_errors, page_errors

    def _measure_header(self, page):
        return page.evaluate(
            """() => {
                const vw = window.innerWidth;
                const vh = window.innerHeight;
                const amap = document.querySelector('.amap');
                const hdr = document.querySelector('.amap header');
                const hdrScroll = document.getElementById('hdrScroll');
                const chips = document.getElementById('chips');
                const stage = document.getElementById('stage');
                const aside = document.getElementById('aside');
                const spacer = document.querySelector('.amap .spacer');
                const clk = document.querySelector('.amap .chips .clk');
                const buttons = Array.from(hdr.querySelectorAll('button'));
                const visibleControls = [];
                for (const b of buttons) {
                    const cs = getComputedStyle(b);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    const r = b.getBoundingClientRect();
                    visibleControls.push({
                        id: b.id || '',
                        cls: b.className || '',
                        text: (b.textContent || '').trim(),
                        inScroll: Boolean(hdrScroll && hdrScroll.contains(b)),
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                        cx: r.left + r.width / 2,
                        cy: r.top + r.height / 2,
                    });
                }
                const chipsRect = chips.getBoundingClientRect();
                const hdrRect = hdr.getBoundingClientRect();
                const hdrScrollRect = hdrScroll ? hdrScroll.getBoundingClientRect() : null;
                const stageRect = stage.getBoundingClientRect();
                return {
                    vw,
                    vh,
                    docScrollW: document.documentElement.scrollWidth,
                    amapScrollW: amap.scrollWidth,
                    amapOverflowY: getComputedStyle(amap).overflowY,
                    hdrScrollW: hdr.scrollWidth,
                    hdrClientW: hdr.clientWidth,
                    hdrHeight: hdrRect.height,
                    hdrScrollOverflowX: hdrScroll ? getComputedStyle(hdrScroll).overflowX : null,
                    hdrScrollRight: hdrScrollRect ? hdrScrollRect.right : null,
                    chipsWidth: chipsRect.width,
                    chipsHeight: chipsRect.height,
                    chipsRight: chipsRect.right,
                    chipsScrollW: chips.scrollWidth,
                    clkFontSize: clk ? parseFloat(getComputedStyle(clk).fontSize) : null,
                    spacerDisplay: spacer ? getComputedStyle(spacer).display : null,
                    asideDisplay: aside ? getComputedStyle(aside).display : null,
                    stageHeight: stageRect.height,
                    visibleControls,
                };
            }"""
        )

    def test_header_reflow_and_icon_targets_across_viewports(self):
        tol = 0.5
        for width, height in self.VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    m = self._measure_header(page)

                    self.assertLessEqual(
                        m["docScrollW"],
                        width + tol,
                        f"Document overflowed horizontally at {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["hdrScrollW"],
                        width + tol,
                        f"Header overflowed horizontally at {width}x{height}: {m}",
                    )
                    self.assertGreater(m["chipsWidth"], 0, f"#chips collapsed at {width}x{height}: {m}")
                    self.assertGreater(m["chipsHeight"], 0, f"#chips has zero height at {width}x{height}: {m}")
                    if width > 600:
                        self.assertLessEqual(
                            m["chipsRight"],
                            width + tol,
                            f"#chips clipped right edge at {width}x{height}: {m}",
                        )
                    else:
                        self.assertLessEqual(
                            m["hdrHeight"],
                            104.0 + tol,
                            f"Compact mobile header exceeded 104px at {width}x{height}: {m}",
                        )
                        self.assertEqual(m["hdrScrollOverflowX"], "auto")
                        self.assertLessEqual(m["hdrScrollRight"], width + tol)

                    controls_by_id = {}
                    for ctrl in m["visibleControls"]:
                        if width > 600 or not ctrl["inScroll"]:
                            self.assertGreaterEqual(
                                ctrl["left"],
                                -tol,
                                f"Control clipped left at {width}x{height}: {ctrl}",
                            )
                            self.assertLessEqual(
                                ctrl["right"],
                                width + tol,
                                f"Control clipped right at {width}x{height}: {ctrl}",
                            )
                        self.assertGreaterEqual(
                            ctrl["height"],
                            44.0 - tol,
                            f"Control shorter than 44px at {width}x{height}: {ctrl}",
                        )
                        if ctrl["id"]:
                            controls_by_id[ctrl["id"]] = ctrl

                    for icon_id in ("bGear", "bHome"):
                        self.assertIn(icon_id, controls_by_id, f"Missing {icon_id} at {width}x{height}")
                        icon = controls_by_id[icon_id]
                        self.assertGreaterEqual(
                            icon["width"],
                            44.0 - tol,
                            f"#{icon_id} width < 44px at {width}x{height}: {icon}",
                        )
                        self.assertGreaterEqual(
                            icon["height"],
                            44.0 - tol,
                            f"#{icon_id} height < 44px at {width}x{height}: {icon}",
                        )

                    gear = controls_by_id["bGear"]
                    home = controls_by_id["bHome"]
                    center_dist = math.hypot(home["cx"] - gear["cx"], home["cy"] - gear["cy"])
                    self.assertGreaterEqual(
                        center_dist,
                        44.0 - tol,
                        f"#bGear and #bHome too close ({center_dist:.1f}px) at {width}x{height}",
                    )

                    self.assertGreaterEqual(
                        m["stageHeight"],
                        260.0 - tol,
                        f"#stage crushed below 260px at {width}x{height}: {m}",
                    )

                    if width == 1280:
                        self.assertAlmostEqual(m["hdrHeight"], 56.0, delta=2.0)
                        self.assertEqual(m["asideDisplay"], "flex")
                        self.assertNotEqual(m["spacerDisplay"], "none")
                    else:
                        self.assertEqual(m["spacerDisplay"], "none")
                        self.assertEqual(m["amapOverflowY"], "auto")
                        self.assertAlmostEqual(m["clkFontSize"], 20.0, delta=0.5)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_long_warning_chip_edit_mode_and_extra_scenes_at_320px(self):
        tol = 0.5
        context, page, console_errors, page_errors = self._open_map(320, 568)
        try:
            # 1. Inject long status error chip and verify it stays inside scrollable strip with zero page overflow
            page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.connWarn = true;
                    core.connLabel = 'AUTH FAILED (STATES?SCOPE=MAP HTTP 503)';
                    core.paintChips();
                }"""
            )
            m_warn = self._measure_header(page)
            self.assertLessEqual(m_warn["hdrScrollW"], 320 + tol)
            self.assertLessEqual(m_warn["docScrollW"], 320 + tol)
            self.assertLessEqual(m_warn["hdrHeight"], 104.0 + tol)
            self.assertLessEqual(m_warn["hdrScrollRight"], 320 + tol)
            self.assertGreater(m_warn["chipsWidth"], 200)

            # 2. Enter edit mode with #bUndo and #bDone visible + extra scene buttons
            page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.L.scenes = core.L.scenes.concat([
                        { name: 'Focus', rooms: { living_room: 80 } },
                        { name: 'Dinner', rooms: { dining_room: 70 } },
                    ]);
                    core.paintScenes();
                    core.setEdit(true);
                    document.getElementById('bUndo').classList.remove('hide');
                }"""
            )
            m_edit = self._measure_header(page)
            self.assertLessEqual(m_edit["hdrScrollW"], 320 + tol)
            self.assertLessEqual(m_edit["docScrollW"], 320 + tol)
            self.assertLessEqual(m_edit["hdrHeight"], 104.0 + tol)
            self.assertGreaterEqual(m_edit["stageHeight"], 260.0 - tol)

            by_id = {c["id"]: c for c in m_edit["visibleControls"] if c["id"]}
            self.assertNotIn("bEdit", by_id)
            self.assertIn("bDone", by_id)
            self.assertIn("bUndo", by_id)
            for icon_id in ("bUndo", "bGear", "bHome"):
                self.assertGreaterEqual(by_id[icon_id]["width"], 44.0 - tol)
                self.assertGreaterEqual(by_id[icon_id]["height"], 44.0 - tol)
            for ctrl in m_edit["visibleControls"]:
                if not ctrl["inScroll"]:
                    self.assertGreaterEqual(ctrl["left"], -tol)
                    self.assertLessEqual(ctrl["right"], 320 + tol)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
