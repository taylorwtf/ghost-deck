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

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        raw = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestMapHeaderReflowStaticGuards(unittest.TestCase):
    def _read_amap_style(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        # Normalize JS template interpolations like ${P.dim} so rule bodies can be matched cleanly.
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        return js, css

    def _extract_css_regions(self, filename, content):
        if filename.endswith(".html"):
            regions = re.findall(r"<style[^>]*>(.*?)</style>", content, re.DOTALL)
            self.assertTrue(regions, f"Expected at least one <style> block in deck/{filename}")
            return regions
        m = re.search(r"const STYLE = `(.*?)`;", content, re.DOTALL)
        self.assertIsNotNone(m, f"Expected STYLE template literal in deck/{filename}")
        return [re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))]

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

        forbidden_css = (
            (r"(?<![a-zA-Z-])gap\s*:", "flexbox/grid gap"),
            (r"\bclamp\s*\(", "CSS clamp()"),
            (r"(?<![a-zA-Z-])min\s*\(", "CSS min()"),
            (r"(?<![a-zA-Z-])max\s*\(", "CSS max()"),
            (r"\btransform-box\s*:", "CSS transform-box"),
        )
        for filename in ("index.html", "map_es56.html", "amap_es56.js"):
            with open(os.path.join(DECK_DIR, filename), "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIsNone(
                re.search(r"\.style\.gap\b", content),
                f"Forbidden Chrome 56 inline .style.gap detected in deck/{filename}",
            )
            for idx, region in enumerate(self._extract_css_regions(filename, content)):
                for pattern, label in forbidden_css:
                    self.assertIsNone(
                        re.search(pattern, region),
                        f"Forbidden Chrome 56 CSS feature ({label}) in deck/{filename} style block #{idx}",
                    )

        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            index_html = fh.read()
        fetch_match = re.search(
            r"window\.fetch\s*=\s*function\s*\(\s*input\s*,\s*init\s*\)\s*\{(.*?)\n\s*\};",
            index_html,
            re.DOTALL,
        )
        self.assertIsNotNone(fetch_match, "Expected window.fetch wrapper in deck/index.html")
        self.assertRegex(
            fetch_match.group(1),
            r'if\s*\(\s*!init\.credentials\s*\)\s*\{?\s*init\.credentials\s*=\s*["\']same-origin["\']',
            "Protected window.fetch wrapper in deck/index.html must default credentials to 'same-origin'",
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
                    self.assertLessEqual(
                        m["chipsRight"],
                        width + tol,
                        f"#chips clipped right edge at {width}x{height}: {m}",
                    )

                    controls_by_id = {}
                    for ctrl in m["visibleControls"]:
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
            # 1. Inject long status error chip and verify it wraps inside 320px without horizontal overflow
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
            self.assertLessEqual(m_warn["chipsRight"], 320 + tol)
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
            self.assertGreaterEqual(m_edit["stageHeight"], 260.0 - tol)

            by_id = {c["id"]: c for c in m_edit["visibleControls"] if c["id"]}
            self.assertNotIn("bEdit", by_id)
            self.assertIn("bDone", by_id)
            self.assertIn("bUndo", by_id)
            for icon_id in ("bUndo", "bGear", "bHome"):
                self.assertGreaterEqual(by_id[icon_id]["width"], 44.0 - tol)
                self.assertGreaterEqual(by_id[icon_id]["height"], 44.0 - tol)
            for ctrl in m_edit["visibleControls"]:
                self.assertGreaterEqual(ctrl["left"], -tol)
                self.assertLessEqual(ctrl["right"], 320 + tol)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_chrome56_dialog_ring_press_and_wrapping_flex_shims(self):
        tol = 1.0
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # 1. Verify .amap .item .lvl stays anchored at left: 0, bottom: 0 with 0px margin-left
            lvl_metrics = page.evaluate(
                """() => {
                    const item = document.querySelector('#tray .item .lvl');
                    if (!item) return null;
                    const parentRect = item.parentElement.getBoundingClientRect();
                    const rect = item.getBoundingClientRect();
                    const cs = getComputedStyle(item);
                    return {
                        marginLeft: parseFloat(cs.marginLeft) || 0,
                        leftDelta: Math.abs(rect.left - parentRect.left),
                        bottomDelta: Math.abs(rect.bottom - parentRect.bottom),
                    };
                }"""
            )
            self.assertIsNotNone(lvl_metrics, "Expected an active lamp .lvl bar in #tray")
            self.assertEqual(lvl_metrics["marginLeft"], 0.0)
            self.assertLessEqual(lvl_metrics["leftDelta"], tol)
            self.assertLessEqual(lvl_metrics["bottomDelta"], tol)

            # 2. Verify centered SVG ring press scaling via `r` attribute without transform-box
            press_metrics = page.evaluate(
                """() => {
                    const lamp = document.querySelector('g.lamp[data-light]');
                    const ring = lamp.querySelector('.ring');
                    const before = {
                        r: parseFloat(ring.getAttribute('r')),
                        cx: parseFloat(ring.getAttribute('cx')),
                        cy: parseFloat(ring.getAttribute('cy')),
                        transformBox: getComputedStyle(ring).transformBox,
                    };
                    const r = lamp.getBoundingClientRect();
                    lamp.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, pointerId: 1, pointerType: 'mouse'
                    }));
                    const during = {
                        hasPress: lamp.classList.contains('press'),
                        r: parseFloat(ring.getAttribute('r')),
                        cx: parseFloat(ring.getAttribute('cx')),
                        cy: parseFloat(ring.getAttribute('cy')),
                    };
                    window.amap.core.act.moved = true;
                    document.getElementById('svg').dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, pointerId: 1, pointerType: 'mouse'
                    }));
                    const after = {
                        hasPress: lamp.classList.contains('press'),
                        r: parseFloat(ring.getAttribute('r')),
                    };
                    return { before, during, after };
                }"""
            )
            self.assertAlmostEqual(press_metrics["before"]["r"], 13.0, delta=0.1)
            self.assertTrue(press_metrics["during"]["hasPress"])
            self.assertGreater(press_metrics["during"]["r"], 15.0)
            self.assertEqual(press_metrics["during"]["cx"], press_metrics["before"]["cx"])
            self.assertEqual(press_metrics["during"]["cy"], press_metrics["before"]["cy"])
            self.assertFalse(press_metrics["after"]["hasPress"])
            self.assertAlmostEqual(press_metrics["after"]["r"], 13.0, delta=0.1)

            # 3. Verify #sheet wrapping containers (.hd, .swatches, .row, .achips) have no horizontal overflow
            sheet_metrics = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet('light.living_room_lr1');
                    const sheet = document.getElementById('sheet');
                    const sr = sheet.getBoundingClientRect();
                    const check = (sel) => {
                        const el = sheet.querySelector(sel);
                        if (!el) return null;
                        const kids = Array.from(el.children).filter(c => getComputedStyle(c).display !== 'none');
                        const minLeft = Math.min(...kids.map(k => k.getBoundingClientRect().left));
                        const maxRight = Math.max(...kids.map(k => k.getBoundingClientRect().right));
                        return {
                            count: kids.length,
                            leftOverflow: Math.max(0, sr.left - minLeft),
                            rightOverflow: Math.max(0, maxRight - sr.right),
                        };
                    };
                    return {
                        sheetOverflowX: sheet.scrollWidth - sheet.clientWidth,
                        hd: check('.hd'),
                        swatches: check('.swatches'),
                        row: check('.row'),
                        achips: check('.achips'),
                    };
                }"""
            )
            self.assertLessEqual(sheet_metrics["sheetOverflowX"], tol, f"#sheet overflowed horizontally: {sheet_metrics}")
            for key in ("hd", "swatches", "row", "achips"):
                self.assertIsNotNone(sheet_metrics[key], f"Missing {key} in #sheet")
                self.assertGreater(sheet_metrics[key]["count"], 0)
                self.assertLessEqual(sheet_metrics[key]["leftOverflow"], tol)
                self.assertLessEqual(sheet_metrics[key]["rightOverflow"], tol)

            # 4. Verify edit tray button bar wraps cleanly with zero horizontal overflow in #tray
            tray_metrics = page.evaluate(
                """() => {
                    window.amap.core.setEdit(true);
                    const tray = document.getElementById('tray');
                    const btns = Array.from(tray.querySelectorAll('.tray-edit-btns > button'));
                    const rects = btns.map(b => b.getBoundingClientRect());
                    const rowTops = Array.from(new Set(rects.map(r => Math.round(r.top)))).sort((a, b) => a - b);
                    const firstRowLeft = Math.min(...rects.filter(r => Math.round(r.top) === rowTops[0]).map(r => r.left));
                    const secondRowLeft = rowTops.length > 1
                        ? Math.min(...rects.filter(r => Math.round(r.top) === rowTops[1]).map(r => r.left))
                        : firstRowLeft;
                    return {
                        trayOverflowX: tray.scrollWidth - tray.clientWidth,
                        btnCount: btns.length,
                        rowCount: rowTops.length,
                        wrappedIndentDelta: Math.abs(secondRowLeft - firstRowLeft),
                        styleGap: tray.querySelector('.tray-edit-bar').style.gap || '',
                    };
                }"""
            )
            self.assertEqual(tray_metrics["styleGap"], "")
            self.assertEqual(tray_metrics["btnCount"], 5)
            self.assertLessEqual(tray_metrics["trayOverflowX"], tol, f"#tray overflowed horizontally: {tray_metrics}")
            self.assertLessEqual(tray_metrics["wrappedIndentDelta"], tol, f"Wrapped edit buttons indented: {tray_metrics}")

            # 5. Verify dialog sizing (520px on desktop, <= 92vw on narrow viewport) and .trow no overflow
            dlg_desktop = page.evaluate(
                """() => {
                    const dlg = document.getElementById('dlgSettings');
                    dlg.showModal();
                    const r = dlg.getBoundingClientRect();
                    const res = { width: r.width, overflowX: dlg.scrollWidth - dlg.clientWidth };
                    dlg.close();
                    return res;
                }"""
            )
            self.assertAlmostEqual(dlg_desktop["width"], 520.0, delta=2.0)
            self.assertLessEqual(dlg_desktop["overflowX"], tol)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

        # Verify narrow-viewport dialog respects max-width: 92vw
        context_n, page_n, c_err_n, p_err_n = self._open_map(360, 640)
        try:
            dlg_narrow = page_n.evaluate(
                """() => {
                    const dlg = document.getElementById('dlgSettings');
                    dlg.showModal();
                    const r = dlg.getBoundingClientRect();
                    const res = { width: r.width, overflowX: dlg.scrollWidth - dlg.clientWidth };
                    dlg.close();
                    return res;
                }"""
            )
            self.assertLessEqual(dlg_narrow["width"], 360 * 0.92 + 2.0)
            self.assertLessEqual(dlg_narrow["overflowX"], tol)
            self.assertEqual(c_err_n, [])
            self.assertEqual(p_err_n, [])
        finally:
            context_n.close()


if __name__ == "__main__":
    unittest.main()
