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

    def test_hud_narr_and_alrbox_wrapping_rules(self):
        css = self._read_index_style()

        narr_rule = re.search(r"#narr\{[^}]*\}", css)
        self.assertIsNotNone(narr_rule, "Expected #narr CSS rule in deck/index.html")
        self.assertIn("white-space:normal", narr_rule.group(0))
        self.assertIn("overflow-wrap:break-word", narr_rule.group(0))
        self.assertIn("word-wrap:break-word", narr_rule.group(0))
        self.assertIn("flex:0 0 auto", narr_rule.group(0))
        self.assertNotIn("white-space:nowrap", narr_rule.group(0))
        self.assertNotIn("text-overflow:ellipsis", narr_rule.group(0))

        alr_row = re.search(r"#alrBox \.alr\{[^}]*\}", css)
        self.assertIsNotNone(alr_row, "Expected #alrBox .alr CSS rule")
        self.assertIn("flex-wrap:wrap", alr_row.group(0))

        alr_at = re.search(r"#alrBox \.alr \.at\{[^}]*\}", css)
        self.assertIsNotNone(alr_at, "Expected #alrBox .alr .at CSS rule")
        self.assertIn("width:auto", alr_at.group(0))
        self.assertIn("min-width:3.5em", alr_at.group(0))
        self.assertIn("flex:0 0 auto", alr_at.group(0))
        self.assertIn("white-space:nowrap", alr_at.group(0))
        self.assertIsNone(re.search(r"\b\d+px\b", alr_at.group(0)), f"Fixed px width found in #alrBox .alr .at: {alr_at.group(0)}")

        alr_ar = re.search(r"#alrBox \.alr \.ar\{[^}]*\}", css)
        self.assertIsNotNone(alr_ar, "Expected #alrBox .alr .ar CSS rule")
        self.assertIn("width:auto", alr_ar.group(0))
        self.assertIn("flex:0 1 auto", alr_ar.group(0))
        self.assertIn("min-width:0", alr_ar.group(0))
        self.assertIn("max-width:100%", alr_ar.group(0))
        self.assertIn("white-space:normal", alr_ar.group(0))
        self.assertIn("overflow-wrap:break-word", alr_ar.group(0))
        self.assertIsNone(re.search(r"\b\d+px\b", alr_ar.group(0)), f"Fixed px width found in #alrBox .alr .ar: {alr_ar.group(0)}")

        alr_dim = re.search(r"#alrBox \.alr>\.dim\{[^}]*\}", css)
        self.assertIsNotNone(alr_dim, "Expected #alrBox .alr>.dim CSS rule")
        self.assertIn("flex:1 1 10rem", alr_dim.group(0))
        self.assertIn("min-width:0", alr_dim.group(0))
        self.assertIn("white-space:normal", alr_dim.group(0))
        self.assertIn("word-wrap:break-word", alr_dim.group(0))
        self.assertIn("overflow-wrap:break-word", alr_dim.group(0))
        self.assertIsNone(
            re.search(r"#alrBox \.alr>div:last-child\{", css),
            "Stale #alrBox .alr>div:last-child rule should be replaced by #alrBox .alr>.dim",
        )

        alr_act = re.search(r"#alrBox \.alr \.alr-act\{[^}]*\}", css)
        self.assertIsNotNone(alr_act, "Expected #alrBox .alr .alr-act CSS rule")
        self.assertIn("flex:0 0 auto", alr_act.group(0))
        self.assertIn("white-space:nowrap", alr_act.group(0))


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

    def test_hud_narr_and_alrbox_wrap_without_overlap_or_clipping(self):
        for vw, vh in ((960, 600), (800, 600), (1280, 800), (767, 600)):
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """() => {
                        var nowS = Math.floor(Date.now() / 1000);
                        window.INS = {
                            contacts: {
                                'w:11': { label: 'CORP-GUEST-5G', slope: 6.4, last_rssi: -52, last_ago: 12 },
                                'w:22': { label: 'LAB-IOT-MESH-ALPHA', slope: -5.2, last_rssi: -78, last_ago: 20 },
                                'w:33': { label: 'SILENT-NODE', slope: 0, last_rssi: -80, last_ago: 1800 }
                            },
                            arrivals: ['w:11', 'w:22'],
                            approaching: ['w:11'],
                            receding: ['w:22']
                        };
                        if (typeof narr === 'function') narr();

                        var alerts = [
                            {
                                id: 'alr-1',
                                ts: new Date((nowS - 45000) * 1000).toISOString(),
                                sev: 'HIGH',
                                rule: 'EVIL_TWIN_SSID_CONFLICT',
                                data: 'bssid=aa:bb:cc:dd:ee:01,ff:ee:dd:cc:bb:02 ssid=CORP-SECURE-ENTERPRISE-5GHZ'
                            },
                            {
                                id: 'alr-2',
                                ts: new Date((nowS - 3600) * 1000).toISOString(),
                                sev: 'INFO',
                                rule: 'OPEN_CIPHER_DETECTED',
                                data: 'unencrypted beacon on ch149 00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd'
                            },
                            {
                                id: 'alr-3',
                                ts: new Date((nowS - 180) * 1000).toISOString(),
                                sev: 'HIGH',
                                rule: 'NEW_BSSID_WATCHLIST_HIT',
                                data: 'seen on 5.8GHz band near north perimeter'
                            }
                        ];
                        window.ACKS = { 'alr-1': 'ACK' };
                        if (typeof reconcileAlrBox === 'function') reconcileAlrBox(alerts, nowS);
                    }"""
                )
                page.wait_for_timeout(100)

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(100)
                        m = page.evaluate(
                            """() => {
                                var narr = document.getElementById('narr');
                                var alrMod = document.getElementById('alrMod');
                                var alrBox = document.getElementById('alrBox');
                                var alrFoot = document.getElementById('alrFoot');
                                var boxRect = alrBox.getBoundingClientRect();
                                var modRect = alrMod.getBoundingClientRect();
                                var footRect = alrFoot.getBoundingClientRect();
                                var rows = Array.from(alrBox.querySelectorAll('.alr')).map(function(row) {
                                    var at = row.querySelector('.at');
                                    var ar = row.querySelector('.ar');
                                    var dim = row.querySelector('.dim');
                                    var acts = Array.from(row.querySelectorAll('.alr-act')).map(function(a) {
                                        var r = a.getBoundingClientRect();
                                        return { text: a.textContent.trim(), left: r.left, right: r.right, top: r.top, bottom: r.bottom };
                                    });
                                    var atR = at.getBoundingClientRect();
                                    var arR = ar.getBoundingClientRect();
                                    var dimR = dim.getBoundingClientRect();
                                    return {
                                        atText: at.textContent.trim(),
                                        atRect: { left: atR.left, right: atR.right, top: atR.top, bottom: atR.bottom },
                                        arRect: { left: arR.left, right: arR.right, top: arR.top, bottom: arR.bottom },
                                        arScrollW: ar.scrollWidth,
                                        arClientW: ar.clientWidth,
                                        dimRect: { left: dimR.left, right: dimR.right, top: dimR.top, bottom: dimR.bottom },
                                        dimScrollW: dim.scrollWidth,
                                        dimClientW: dim.clientWidth,
                                        acts: acts
                                    };
                                });
                                return {
                                    narrScrollW: narr.scrollWidth,
                                    narrClientW: narr.clientWidth,
                                    narrWhiteSpace: getComputedStyle(narr).whiteSpace,
                                    alrBoxScrollW: alrBox.scrollWidth,
                                    alrBoxClientW: alrBox.clientWidth,
                                    boxLeft: boxRect.left,
                                    boxRight: boxRect.right,
                                    modBottom: modRect.bottom,
                                    footBottom: footRect.bottom,
                                    rows: rows
                                };
                            }"""
                        )
                        self.assertEqual(m["narrWhiteSpace"], "normal", f"#narr white-space not normal: {m}")
                        self.assertLessEqual(
                            m["narrScrollW"],
                            m["narrClientW"] + 1.0,
                            f"#narr clipped horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["alrBoxScrollW"],
                            m["alrBoxClientW"] + 1.0,
                            f"#alrBox overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["footBottom"],
                            m["modBottom"] + 1.5,
                            f"#alrFoot pushed outside #alrMod at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(len(m["rows"]), 3, f"Expected 3 alert rows: {m}")
                        for row in m["rows"]:
                            at_r = row["atRect"]
                            ar_r = row["arRect"]
                            same_line_no_overlap = at_r["right"] <= ar_r["left"] + 0.5
                            wrapped_below = ar_r["top"] >= at_r["bottom"] - 0.5
                            self.assertTrue(
                                same_line_no_overlap or wrapped_below,
                                f".at overlapped .ar at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertLessEqual(
                                row["arScrollW"],
                                row["arClientW"] + 1.0,
                                f".ar clipped horizontally at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertLessEqual(
                                row["dimScrollW"],
                                row["dimClientW"] + 1.0,
                                f".dim clipped horizontally at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertEqual(len(row["acts"]), 2, f"Expected ACK and DIS actions: {row}")
                            for act in row["acts"]:
                                self.assertGreaterEqual(
                                    act["left"],
                                    m["boxLeft"] - 0.5,
                                    f"Action {act['text']} overflowed left of #alrBox at {vw}x{vh} @ {root_px}: {act}",
                                )
                                self.assertLessEqual(
                                    act["right"],
                                    m["boxRight"] + 0.5,
                                    f"Action {act['text']} overflowed right of #alrBox at {vw}x{vh} @ {root_px}: {act}",
                                )
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
