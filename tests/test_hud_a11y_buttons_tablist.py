#!/usr/bin/env python3
"""Playwright and static guardrail tests for native HUD buttons and ARIA tablist semantics."""

import os
import re
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None

EXPECTED_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")


class TestHudButtonsStaticGuardrails(unittest.TestCase):
    def test_chrome56_css_and_es5_syntax_in_tablist_handler(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()

        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match)
        css = style_match.group(1)
        self.assertNotIn(":focus-visible", css)
        self.assertIn("button{font:inherit;color:inherit;background:transparent;border:0", css)

        start = html.index('var tabListEl=$("tabs");')
        end = html.index("function getViewOrder()", start)
        snippet = html[start:end]
        for pattern, label in (
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
        ):
            self.assertIsNone(
                re.search(pattern, snippet),
                f"Forbidden post-ES5 syntax in tablist keydown handler ({label})",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudNativeButtonsAndTablist(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "hud-a11y-buttons-tablist-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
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

    def _open_deck(self, width=1024, height=600):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#tabs .tab", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
                if (document.activeElement && document.activeElement.blur) {
                    document.activeElement.blur();
                }
            }"""
        )
        page.wait_for_timeout(100)
        return context, page

    def _assert_native_focusable_button(self, page, selector):
        info = page.evaluate(
            """(sel) => {
                var el = document.querySelector(sel);
                if (!el) return null;
                el.focus();
                var cs = getComputedStyle(el);
                return {
                    tag: el.tagName,
                    type: el.getAttribute('type'),
                    tabIndex: el.tabIndex,
                    focused: document.activeElement === el,
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: parseFloat(cs.outlineWidth) || 0,
                    outlineColor: cs.outlineColor,
                };
            }""",
            selector,
        )
        self.assertIsNotNone(info, f"Missing element: {selector}")
        self.assertEqual(info["tag"], "BUTTON", f"Expected <button> for {selector}, got {info['tag']}")
        self.assertEqual(info["type"], "button", f"Expected type='button' for {selector}")
        self.assertGreaterEqual(info["tabIndex"], 0, f"Expected tabIndex >= 0 for {selector}")
        self.assertTrue(info["focused"], f"Element failed to receive focus: {selector}")
        self.assertEqual(info["outlineStyle"], "solid", f"Missing solid focus outline on {selector}")
        self.assertGreaterEqual(info["outlineWidth"], 2.0, f"Focus outline too thin on {selector}")
        self.assertEqual(info["outlineColor"], "rgb(45, 204, 211)", f"Unexpected outline color on {selector}")

    def test_all_hud_controls_and_tabs_are_focusable_native_buttons(self):
        context, page = self._open_deck(1280, 800)
        try:
            # Top bar controls
            for sel in ("#findBtn", "#opBtn", "#sndBtn", "#eyeBtn", "#nightBtn", "#keysBtn"):
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)

            # Time machine controls (show #tmrail)
            page.evaluate("() => { document.getElementById('tmrail').style.display = 'flex'; }")
            for sel in ("#tmpb", "#tmlv"):
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)

            # All 9 navigation tabs
            for v in EXPECTED_VIEWS:
                sel = f'#tabs .tab[data-v="{v}"]'
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)

            # HUD operator dock & anomaly export
            page.evaluate("() => setView('hud')")
            for sel in ("#opCycleBtn", "#opGenBtn", "#alrExport"):
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)

            # Forensics export
            page.evaluate("() => setView('fx')")
            self._assert_native_focusable_button(page, "#btnExport")

            # Field filter pills
            page.evaluate("() => setView('field')")
            for layer in ("wifi", "lte", "evt", "watch"):
                sel = f'#fbar .tb[data-l="{layer}"]'
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)

            # Deck controls scene triggers & action grid buttons
            page.evaluate("() => setView('act')")
            for scene in ("patrol", "hunt", "sleep"):
                sel = f'#sceneRow .btn[data-s="{scene}"]'
                with self.subTest(control=sel):
                    self._assert_native_focusable_button(page, sel)
            act_btn_count = page.evaluate(
                "() => document.querySelectorAll('#actGrid button.btn[type=\"button\"]').length"
            )
            self.assertEqual(act_btn_count, 9)

            # Overlays: rep, drawer, pal, opDrawer
            for ovl_id, selectors in (
                ("rep", ("#repX", "#repCopy")),
                ("drawer", ("#dwX", "#dwNB", "#dwS")),
                ("pal", ("#palX",)),
                ("opDrawer", ("#opDrwX", "#opGoBtn", "#opPresets .op-chip:nth-child(1)", "#opPresets .op-chip:nth-child(4)")),
            ):
                page.evaluate("(id) => { document.getElementById(id).style.display = 'block'; }", ovl_id)
                for sel in selectors:
                    with self.subTest(overlay=ovl_id, control=sel):
                        self._assert_native_focusable_button(page, sel)
                page.evaluate("(id) => { document.getElementById(id).style.display = 'none'; }", ovl_id)
        finally:
            context.close()

    def test_tablist_roles_aria_selected_and_arrow_key_navigation(self):
        context, page = self._open_deck(1024, 600)
        try:
            tablist_role = page.evaluate("() => document.getElementById('tabs').getAttribute('role')")
            self.assertEqual(tablist_role, "tablist")

            tab_meta = page.evaluate(
                """() => Array.prototype.slice.call(document.querySelectorAll('#tabs .tab')).map(function(el) {
                    return {
                        tag: el.tagName,
                        role: el.getAttribute('role'),
                        view: el.getAttribute('data-v'),
                        selected: el.getAttribute('aria-selected'),
                        controls: el.getAttribute('aria-controls'),
                        tabIndex: el.tabIndex
                    };
                })"""
            )
            self.assertEqual(len(tab_meta), 9)
            for idx, item in enumerate(tab_meta):
                self.assertEqual(item["tag"], "BUTTON")
                self.assertEqual(item["role"], "tab")
                self.assertEqual(item["controls"], "v-" + item["view"])
                self.assertEqual(item["tabIndex"], 0)
                self.assertEqual(item["selected"], "true" if idx == 0 else "false")

            # Focus HUD tab and navigate with ArrowRight, ArrowLeft, End, Home
            page.focus('#tabs .tab[data-v="hud"]')
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.evaluate("() => VIEW"), "wifi")
            self.assertEqual(
                page.evaluate("() => document.activeElement.getAttribute('data-v')"),
                "wifi",
            )
            self.assertEqual(
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"wifi\"]').getAttribute('aria-selected')"),
                "true",
            )
            self.assertEqual(
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"hud\"]').getAttribute('aria-selected')"),
                "false",
            )

            # ArrowLeft wraps back to hud, then wraps around to act
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.evaluate("() => VIEW"), "act")
            self.assertEqual(
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"act\"]').getAttribute('aria-selected')"),
                "true",
            )

            # Home jumps to hud, End jumps to act
            page.keyboard.press("Home")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")
            page.keyboard.press("End")
            self.assertEqual(page.evaluate("() => VIEW"), "act")

            # Space and Enter activate a focused tab directly
            page.focus('#tabs .tab[data-v="fx"]')
            page.keyboard.press("Space")
            self.assertEqual(page.evaluate("() => VIEW"), "fx")
            self.assertEqual(
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"fx\"]').getAttribute('aria-selected')"),
                "true",
            )
            page.focus('#tabs .tab[data-v="lte"]')
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => VIEW"), "lte")
            self.assertEqual(
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"lte\"]').getAttribute('aria-selected')"),
                "true",
            )
        finally:
            context.close()

    def test_keyboard_enter_space_activation_and_aria_state_sync(self):
        context, page = self._open_deck(1024, 600)
        try:
            # Stateful toggles: #sndBtn, #eyeBtn, #nightBtn, #keysBtn
            for btn_id, init_pressed, key1, key2 in (
                ("sndBtn", "true", "Space", "Enter"),
                ("eyeBtn", "false", "Enter", "Space"),
                ("nightBtn", "false", "Space", "Enter"),
                ("keysBtn", "true", "Enter", "Space"),
            ):
                with self.subTest(toggle=btn_id):
                    self.assertEqual(
                        page.evaluate("(id) => document.getElementById(id).getAttribute('aria-pressed')", btn_id),
                        init_pressed,
                    )
                    page.focus(f"#{btn_id}")
                    page.keyboard.press(key1)
                    toggled = "false" if init_pressed == "true" else "true"
                    self.assertEqual(
                        page.evaluate("(id) => document.getElementById(id).getAttribute('aria-pressed')", btn_id),
                        toggled,
                    )
                    page.keyboard.press(key2)
                    self.assertEqual(
                        page.evaluate("(id) => document.getElementById(id).getAttribute('aria-pressed')", btn_id),
                        init_pressed,
                    )

            # Time Machine #tmpb aria-pressed + #tmlv reset via Enter/Space
            page.evaluate("() => { document.getElementById('tmrail').style.display = 'flex'; }")
            self.assertEqual(page.evaluate("() => document.getElementById('tmpb').getAttribute('aria-pressed')"), "false")
            page.focus("#tmpb")
            page.keyboard.press("Space")
            self.assertEqual(page.evaluate("() => document.getElementById('tmpb').getAttribute('aria-pressed')"), "true")
            self.assertEqual(page.evaluate("() => document.getElementById('tmpb').textContent"), "PAUSE")
            page.focus("#tmlv")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.getElementById('tmpb').getAttribute('aria-pressed')"), "false")
            self.assertEqual(page.evaluate("() => document.getElementById('tmpb').textContent"), "PLAY")

            # #findBtn / #pal aria-expanded sync (Enter open, #palX Space close, / open, Escape close)
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "false")
            page.focus("#findBtn")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "block")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "true")
            page.focus("#palX")
            page.keyboard.press("Space")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "none")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "false")

            page.keyboard.press("/")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "true")
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "false")

            # #opBtn & #opGenBtn / #opDrawer aria-expanded sync + .op-chip keyboard activation
            self.assertEqual(page.evaluate("() => document.getElementById('opBtn').getAttribute('aria-expanded')"), "false")
            self.assertEqual(page.evaluate("() => document.getElementById('opGenBtn').getAttribute('aria-expanded')"), "false")
            page.focus("#opBtn")
            page.keyboard.press("Space")
            self.assertEqual(page.evaluate("() => document.getElementById('opDrawer').style.display"), "block")
            self.assertEqual(page.evaluate("() => document.getElementById('opBtn').getAttribute('aria-expanded')"), "true")
            self.assertEqual(page.evaluate("() => document.getElementById('opGenBtn').getAttribute('aria-expanded')"), "true")

            page.focus("#opPresets .op-chip:nth-child(1)")
            page.keyboard.press("Enter")
            self.assertIn("cybernetic netrunner", page.evaluate("() => document.getElementById('opPrompt').value"))

            page.focus("#opDrwX")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.getElementById('opDrawer').style.display"), "none")
            self.assertEqual(page.evaluate("() => document.getElementById('opBtn').getAttribute('aria-expanded')"), "false")
            self.assertEqual(page.evaluate("() => document.getElementById('opGenBtn').getAttribute('aria-expanded')"), "false")

            # #fbar .tb filter pills aria-pressed via Enter/Space
            page.evaluate("() => setView('field')")
            page.focus('#fbar .tb[data-l="wifi"]')
            self.assertEqual(
                page.evaluate("() => document.querySelector('#fbar .tb[data-l=\"wifi\"]').getAttribute('aria-pressed')"),
                "true",
            )
            page.keyboard.press("Space")
            self.assertEqual(
                page.evaluate("() => document.querySelector('#fbar .tb[data-l=\"wifi\"]').getAttribute('aria-pressed')"),
                "false",
            )
            page.keyboard.press("Enter")
            self.assertEqual(
                page.evaluate("() => document.querySelector('#fbar .tb[data-l=\"wifi\"]').getAttribute('aria-pressed')"),
                "true",
            )

            # #sceneRow .btn activation via Enter
            page.evaluate("() => setView('act')")
            page.focus('#sceneRow .btn[data-s="hunt"]')
            page.keyboard.press("Enter")
            self.assertIn("HUNT", page.evaluate("() => document.getElementById('sceneLbl').textContent"))
        finally:
            context.close()

    def test_topbar_and_tabs_visual_alignment_at_tablet_and_desktop_viewports(self):
        for width, height in ((1024, 600), (960, 600), (1280, 800)):
            with self.subTest(viewport=f"{width}x{height}"):
                context, page = self._open_deck(width, height)
                try:
                    metrics = page.evaluate(
                        """() => {
                            var vw = window.innerWidth;
                            var tbtns = Array.prototype.slice.call(document.querySelectorAll('#tbtns .tb')).map(function(el) {
                                var r = el.getBoundingClientRect();
                                return { id: el.id, top: r.top, height: r.height, left: r.left, right: r.right };
                            });
                            var tabsBox = document.getElementById('tabs').getBoundingClientRect();
                            var tabs = Array.prototype.slice.call(document.querySelectorAll('#tabs .tab')).map(function(el) {
                                var r = el.getBoundingClientRect();
                                return { v: el.getAttribute('data-v'), width: r.width, height: r.height, left: r.left, right: r.right };
                            });
                            return {
                                vw: vw,
                                docScrollW: document.documentElement.scrollWidth,
                                tbtns: tbtns,
                                tabsBox: { width: tabsBox.width, right: tabsBox.right },
                                tabs: tabs
                            };
                        }"""
                    )
                    self.assertLessEqual(metrics["docScrollW"], width + 0.5)
                    self.assertEqual(len(metrics["tbtns"]), 6)
                    for b in metrics["tbtns"]:
                        self.assertAlmostEqual(b["height"], 26.0, delta=1.0, msg=f"Top button height drift: {b}")
                        self.assertLessEqual(b["right"], width + 0.5, msg=f"Top button clipped: {b}")
                    self.assertEqual(len(metrics["tabs"]), 9)
                    for t in metrics["tabs"]:
                        self.assertAlmostEqual(t["width"], 67.0, delta=2.0, msg=f"Tab width drift: {t}")
                        self.assertAlmostEqual(t["height"], 58.0, delta=1.0, msg=f"Tab height drift: {t}")
                        self.assertLessEqual(t["right"], metrics["tabsBox"]["right"] + 0.5)
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
