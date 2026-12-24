"""Static and Playwright verification for rem typography scaling (WCAG 1.4.4) and reflow (WCAG 1.4.10)."""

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
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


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


class TestRemTypographyStaticAudit(unittest.TestCase):
    def _read_index_style(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(m, "Expected <style> block in deck/index.html")
        return m.group(1)

    def _read_amap_style(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected const STYLE in deck/amap_es56.js")
        return re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))

    def test_zero_px_font_sizes_in_deck_index(self):
        css = self._read_index_style()
        px_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?px", css)
        self.assertEqual(px_font_sizes, [], f"Found fixed px font-size in deck/index.html: {px_font_sizes}")
        px_font_shorthand = re.findall(r"(?<![a-zA-Z-])font\s*:\s*\d+(?:\.\d+)?px", css)
        self.assertEqual(px_font_shorthand, [], f"Found fixed px font shorthand in deck/index.html: {px_font_shorthand}")
        rem_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?rem", css)
        self.assertGreaterEqual(
            len(rem_font_sizes),
            90,
            f"Expected at least 90 rem font-size rules in deck/index.html, got {len(rem_font_sizes)}",
        )
        # html root font-size must stay unset
        html_rule = re.search(r"(?:^|\n)html(?:,body)?\{[^}]*\}", css)
        if html_rule:
            self.assertNotIn("font-size", html_rule.group(0))

    def test_zero_px_font_sizes_in_amap_style(self):
        css = self._read_amap_style()
        px_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?px", css)
        self.assertEqual(px_font_sizes, [], f"Found fixed px font-size in deck/amap_es56.js: {px_font_sizes}")
        px_font_shorthand = re.findall(r"(?<![a-zA-Z-])font\s*:\s*\d+(?:\.\d+)?px", css)
        self.assertEqual(px_font_shorthand, [], f"Found fixed px font shorthand in deck/amap_es56.js: {px_font_shorthand}")
        rem_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?rem", css)
        self.assertEqual(len(rem_font_sizes), 28, f"Expected 28 rem font-size rules in deck/amap_es56.js, got {len(rem_font_sizes)}")
        self.assertIn("font:0.8125rem/1.45 ", css)

    def test_presence_legend_wrapping_rules(self):
        css = self._read_index_style()
        fk_item = re.search(r"\.fx-key \.fk-item\{[^}]*\}", css)
        self.assertIsNotNone(fk_item)
        self.assertIn("white-space:normal", fk_item.group(0))
        self.assertIn("min-width:0", fk_item.group(0))
        self.assertIn("max-width:100%", fk_item.group(0))

        fk_sw = re.search(r"\.fx-key \.fk-sw\{[^}]*\}", css)
        self.assertIsNotNone(fk_sw)
        self.assertIn("flex:0 0 auto", fk_sw.group(0))


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestRemTextResizeAndReflowBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_rem_audit_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-rem-resize"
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
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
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

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(f"{self.base_url}/?deck_token={self.deck_token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }"""
        )
        page.wait_for_timeout(120)
        return ctx, page

    def _open_deck_with_boot(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(f"{self.base_url}/?deck_token={self.deck_token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#bootz #brandTitle", timeout=10000)
        page.wait_for_timeout(180)
        return ctx, page

    def _open_map(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector(".amap header #bHome")
        return ctx, page

    def test_deck_12_elements_scale_2x_and_preserve_16px_baseline(self):
        ctx, page = self._open_deck(1280, 800)
        try:
            selectors = [
                ("body", 14.0),
                ("#word", 17.0),
                ("#sub", 10.0),
                ("#keysBtn", 10.0),
                ("#clock", 19.0),
                ("#date", 9.0),
                ("#tabs .tab .nav-num", 10.0),
                ("#tabs .tab .nav-lbl", 10.0),
                ("#scopeHead .sc-title", 10.0),
                ("#narr", 12.0),
                (".pan-hd", 10.0),
                ("#foot", 10.0),
            ]
            # 100% (16px root)
            base_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, base_sizes):
                self.assertIsNotNone(actual, f"Missing element {sel}")
                self.assertAlmostEqual(actual, expected, delta=0.05, msg=f"16px baseline mismatch for {sel}")

            # 200% (32px root)
            page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
            page.wait_for_timeout(80)
            scaled_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, scaled_sizes):
                self.assertAlmostEqual(actual, expected * 2.0, delta=0.1, msg=f"32px 2x scaling failed for {sel}")
        finally:
            ctx.close()

    def test_amap_11_elements_scale_2x_and_preserve_16px_baseline(self):
        ctx, page = self._open_map(1280, 800)
        try:
            # Open light sheet so sheet controls exist in DOM
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .bar")
            selectors = [
                (".amap header", 13.0),
                (".amap .brand", 11.0),
                (".amap .chips", 13.0),
                (".amap .chips .clk", 32.0),
                ("#bHermes", 12.5),
                (".amap button.scene", 12.5),
                ("#bAllOff", 11.5),
                (".amap aside h2", 10.0),
                (".amap #hint", 10.5),
                (".amap #sheet .hd b", 15.0),
                (".amap .bar .pct", 20.0),
            ]
            base_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, base_sizes):
                self.assertIsNotNone(actual, f"Missing AMap element {sel}")
                self.assertAlmostEqual(actual, expected, delta=0.05, msg=f"16px baseline mismatch for {sel}")

            page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
            page.wait_for_timeout(80)
            scaled_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, scaled_sizes):
                self.assertAlmostEqual(actual, expected * 2.0, delta=0.1, msg=f"32px 2x scaling failed for {sel}")
        finally:
            ctx.close()

    def test_presence_view_zero_horizontal_overflow_at_320px(self):
        ctx, page = self._open_deck(320, 568)
        try:
            page.evaluate(
                """() => {
                    var tab = document.querySelector('#tabs .tab[data-v="pres"]');
                    if (tab) tab.click();
                    if (typeof A11Y !== 'undefined' && A11Y.renderPresLegend) A11Y.renderPresLegend();
                }"""
            )
            page.wait_for_timeout(120)

            for root_px in ("16px", "32px"):
                with self.subTest(root_font_size=root_px):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    m = page.evaluate(
                        """() => {
                            var vp = document.getElementById('v-pres');
                            var leg = document.getElementById('presLegend');
                            var items = Array.from(leg.querySelectorAll('.fk-item')).map(el => {
                                var r = el.getBoundingClientRect();
                                return { text: el.textContent.trim(), width: r.width, right: r.right, height: r.height };
                            });
                            return {
                                vw: window.innerWidth,
                                docScrollW: document.documentElement.scrollWidth,
                                vpClientW: vp.clientWidth,
                                vpScrollW: vp.scrollWidth,
                                legRight: leg.getBoundingClientRect().right,
                                legScrollW: leg.scrollWidth,
                                legClientW: leg.clientWidth,
                                items: items,
                            };
                        }"""
                    )
                    self.assertLessEqual(m["vpScrollW"], m["vpClientW"], f"#v-pres overflowed at {root_px}: {m}")
                    self.assertLessEqual(m["docScrollW"], 320.5, f"Document overflowed at {root_px}: {m}")
                    self.assertLessEqual(m["legRight"], 320.5, f"#presLegend clipped right at {root_px}: {m}")
                    self.assertGreater(len(m["items"]), 0, "Expected #presLegend items to be rendered")
                    for item in m["items"]:
                        self.assertLessEqual(item["right"], 320.5, f"Legend item overflowed 320px at {root_px}: {item}")
        finally:
            ctx.close()

    def test_containers_expand_without_clipping_at_200_percent(self):
        for vw, vh in ((960, 600), (1280, 800)):
            with self.subTest(app="deck", viewport=f"{vw}x{vh}"):
                ctx, page = self._open_deck(vw, vh)
                try:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(120)
                    m = page.evaluate(
                        """() => {
                            const check = (sel) => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return {
                                    sel,
                                    h: r.height,
                                    scrollH: el.scrollHeight,
                                    clientH: el.clientHeight,
                                    overflowY: getComputedStyle(el).overflowY,
                                };
                            };
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                vw: window.innerWidth,
                                top: check('#top'),
                                keysBtn: check('#keysBtn'),
                                tab: check('#tabs .tab'),
                                scopeHead: check('#scopeHead'),
                                panHd: check('.pan-hd'),
                                foot: check('#foot'),
                            };
                        }"""
                    )
                    self.assertLessEqual(m["docScrollW"], vw + 1.0, f"Horizontal overflow at {vw}x{vh} @ 200%: {m}")
                    self.assertGreater(m["top"]["h"], 52.0, f"#top did not expand at 200%: {m['top']}")
                    self.assertGreater(m["keysBtn"]["h"], 26.0, f"#keysBtn did not expand at 200%: {m['keysBtn']}")
                    self.assertLessEqual(m["keysBtn"]["scrollH"], m["keysBtn"]["clientH"] + 2, f"#keysBtn clipped: {m['keysBtn']}")
                    self.assertLessEqual(m["tab"]["scrollH"], m["tab"]["clientH"] + 2, f".tab clipped: {m['tab']}")
                    self.assertLessEqual(m["scopeHead"]["scrollH"], m["scopeHead"]["clientH"] + 2, f"#scopeHead clipped: {m['scopeHead']}")
                    self.assertLessEqual(m["foot"]["scrollH"], m["foot"]["clientH"] + 2, f"#foot clipped: {m['foot']}")
                finally:
                    ctx.close()

            with self.subTest(app="amap", viewport=f"{vw}x{vh}"):
                ctx, page = self._open_map(vw, vh)
                try:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(120)
                    m = page.evaluate(
                        """() => {
                            const check = (sel) => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return {
                                    sel,
                                    h: r.height,
                                    scrollH: el.scrollHeight,
                                    clientH: el.clientHeight,
                                    right: r.right,
                                };
                            };
                            const hdr = document.querySelector('.amap header');
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                hdrScrollW: hdr.scrollWidth,
                                hdrClientW: hdr.clientWidth,
                                hdrH: hdr.getBoundingClientRect().height,
                                hermes: check('#bHermes'),
                                scene: check('.amap button.scene'),
                                item: check('.amap .item'),
                            };
                        }"""
                    )
                    self.assertLessEqual(m["docScrollW"], vw + 1.0, f"AMap overflowed horizontally at {vw}x{vh} @ 200%: {m}")
                    self.assertLessEqual(m["hdrScrollW"], m["hdrClientW"] + 1.0, f"AMap header overflowed at {vw}x{vh} @ 200%: {m}")
                    self.assertGreater(m["hdrH"], 56.0, f"AMap header did not expand at 200%: {m}")
                    self.assertLessEqual(m["hermes"]["scrollH"], m["hermes"]["clientH"] + 2, f"#bHermes clipped: {m['hermes']}")
                    self.assertLessEqual(m["scene"]["scrollH"], m["scene"]["clientH"] + 2, f"scene button clipped: {m['scene']}")
                    if m["item"] and vw >= 1100:
                        self.assertLessEqual(m["item"]["scrollH"], m["item"]["clientH"] + 2, f".item clipped: {m['item']}")
                finally:
                    ctx.close()

    def test_boot_splash_wordmark_reflow_and_no_overlap(self):
        for vw, vh in ((320, 568), (360, 640), (1280, 800)):
            ctx, page = self._open_deck_with_boot(vw, vh)
            try:
                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate(
                            """(sz) => {
                                document.documentElement.style.fontSize = sz;
                                window.dispatchEvent(new Event('resize'));
                            }""",
                            root_px,
                        )
                        page.wait_for_timeout(150)
                        m = page.evaluate(
                            """() => {
                                const rect = (el) => {
                                    const r = el.getBoundingClientRect();
                                    return {
                                        left: r.left,
                                        right: r.right,
                                        top: r.top,
                                        bottom: r.bottom,
                                        width: r.width,
                                        height: r.height,
                                    };
                                };
                                const bz = document.getElementById('bootz');
                                const bt = document.getElementById('brandTitle');
                                const op = document.getElementById('bootOpStage');
                                const eb = document.getElementById('enterB');
                                const sr = document.getElementById('bootStageRow');
                                const bzl = document.getElementById('bootBezel');
                                const opStyle = getComputedStyle(op);
                                return {
                                    vw: window.innerWidth,
                                    vh: window.innerHeight,
                                    docScrollW: document.documentElement.scrollWidth,
                                    bootz: {
                                        clientW: bz.clientWidth,
                                        scrollW: bz.scrollWidth,
                                        clientH: bz.clientHeight,
                                        scrollH: bz.scrollHeight,
                                        overflowY: getComputedStyle(bz).overflowY,
                                    },
                                    brandTitle: Object.assign(rect(bt), {
                                        scrollW: bt.scrollWidth,
                                        clientW: bt.clientWidth,
                                        fontSize: parseFloat(getComputedStyle(bt).fontSize),
                                    }),
                                    bootOpStage: Object.assign(rect(op), {
                                        visible: opStyle.display !== 'none' && opStyle.visibility !== 'hidden',
                                    }),
                                    enterB: Object.assign(rect(eb), {
                                        scrollW: eb.scrollWidth,
                                        clientW: eb.clientWidth,
                                    }),
                                    stageRow: rect(sr),
                                    bezel: rect(bzl),
                                    geom: window.__bootGeom || null,
                                };
                            }"""
                        )
                        self.assertLessEqual(
                            m["bootz"]["scrollW"],
                            m["bootz"]["clientW"] + 1.0,
                            f"#bootz overflowed horizontally at {vw}x{vh} @ {root_px}: {m['bootz']}",
                        )
                        self.assertLessEqual(
                            m["docScrollW"],
                            vw + 1.0,
                            f"Document overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        bt = m["brandTitle"]
                        self.assertGreaterEqual(bt["left"], -0.5, f"#brandTitle clipped left at {vw}x{vh} @ {root_px}: {bt}")
                        self.assertLessEqual(bt["right"], vw + 0.5, f"#brandTitle clipped right at {vw}x{vh} @ {root_px}: {bt}")
                        self.assertLessEqual(
                            bt["scrollW"],
                            bt["clientW"] + 1.0,
                            f"#brandTitle internal overflow at {vw}x{vh} @ {root_px}: {bt}",
                        )

                        op = m["bootOpStage"]
                        if op["visible"]:
                            intersects = (
                                bt["right"] > op["left"] + 0.5
                                and bt["left"] < op["right"] - 0.5
                                and bt["bottom"] > op["top"] + 0.5
                                and bt["top"] < op["bottom"] - 0.5
                            )
                            self.assertFalse(
                                intersects,
                                f"#brandTitle overlapped #bootOpStage at {vw}x{vh} @ {root_px}: bt={bt}, op={op}",
                            )

                        eb = m["enterB"]
                        self.assertGreaterEqual(eb["left"], -0.5, f"#enterB clipped left at {vw}x{vh} @ {root_px}: {eb}")
                        self.assertLessEqual(eb["right"], vw + 0.5, f"#enterB clipped right at {vw}x{vh} @ {root_px}: {eb}")
                        self.assertGreaterEqual(eb["top"], -0.5, f"#enterB clipped top at {vw}x{vh} @ {root_px}: {eb}")
                        self.assertLessEqual(
                            eb["bottom"],
                            max(vh, m["bootz"]["scrollH"]) + 1.0,
                            f"#enterB outside #bootz scroll bounds at {vw}x{vh} @ {root_px}: eb={eb}, bootz={m['bootz']}",
                        )

                        if vw >= 1280:
                            self.assertLessEqual(
                                eb["bottom"],
                                vh + 0.5,
                                f"#enterB outside viewport vertically at {vw}x{vh} @ {root_px}: {eb}",
                            )
                            self.assertLessEqual(
                                m["stageRow"]["bottom"],
                                m["bezel"]["top"] + 0.5,
                                f"#bootStageRow overlapped #bootBezel at {vw}x{vh} @ {root_px}: stage={m['stageRow']}, bezel={m['bezel']}",
                            )
                            if m["geom"]:
                                self.assertGreater(
                                    m["geom"]["pBot"],
                                    m["geom"]["pTop"],
                                    f"syncBootLayout computed non-positive plot height at {vw}x{vh} @ {root_px}: {m['geom']}",
                                )
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
