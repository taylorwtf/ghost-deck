"""Playwright and ES5 regression tests for tab-derived numeric shortcuts and touch swipe navigation."""

import os
import re
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None

EXPECTED_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")


class TestNavShortcutEs5Guardrails(unittest.TestCase):
    def test_nav_helpers_are_es5_and_derive_from_tabs(self):
        with open(os.path.join(DECK_DIR, "index.html"), encoding="utf-8") as fh:
            html = fh.read()

        start = html.index("function getViewOrder()")
        end = html.index("// ===== Stage3 pro layer =====", start)
        snippet = html[start:end]

        self.assertIn('#tabs .tab', snippet)
        self.assertNotIn('["hud","wifi","lte","alr","fx","act"]', snippet)
        self.assertNotIn('"6":"act"', snippet)
        self.assertIn("isSwipeExcludedTarget", snippet)
        self.assertIn("hasActiveSwipeOverlay", snippet)

        for pattern, label in (
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
        ):
            self.assertIsNone(
                re.search(pattern, snippet),
                f"Forbidden post-ES5 syntax in navigation helpers ({label})",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestNavSwipeAndShortcuts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "nav-swipe-shortcut-test-token-0123456789"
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

    def _open_deck(self, viewport=None, dismiss_bootz=True):
        vp = viewport or {"width": 1024, "height": 600}
        context = self.browser.new_context(viewport=vp)
        page = context.new_page()
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#tabs .tab", timeout=10000)
        if dismiss_bootz:
            page.evaluate(
                """() => {
                    var eb = document.getElementById('enterB');
                    if (eb) eb.click();
                    var bz = document.getElementById('bootz');
                    if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                    if (document.activeElement && document.activeElement.blur) {
                        document.activeElement.blur();
                    }
                }"""
            )
            page.wait_for_timeout(120)
        return context, page

    def _dispatch_swipe(self, page, selector, dx, dy=0, use_text_child=False, touch_count=1):
        return page.evaluate(
            """(args) => {
                var el = document.querySelector(args.selector);
                if (!el) return { ok: false, reason: 'missing element: ' + args.selector };
                var target = el;
                if (args.useTextChild) {
                    var txt = document.createTextNode('swipe-text');
                    el.appendChild(txt);
                    target = txt;
                }
                var startX = 300;
                var startY = 200;
                var touches = [];
                for (var i = 0; i < args.touchCount; i++) {
                    touches.push(new Touch({
                        identifier: i + 1,
                        target: target,
                        clientX: startX + i * 20,
                        clientY: startY,
                    }));
                }
                var endTouch = new Touch({
                    identifier: 1,
                    target: target,
                    clientX: startX + args.dx,
                    clientY: startY + args.dy,
                });
                target.dispatchEvent(new TouchEvent('touchstart', {
                    bubbles: true,
                    cancelable: true,
                    touches: touches,
                    targetTouches: touches,
                    changedTouches: touches,
                }));
                target.dispatchEvent(new TouchEvent('touchend', {
                    bubbles: true,
                    cancelable: true,
                    touches: [],
                    targetTouches: [],
                    changedTouches: [endTouch],
                }));
                if (args.useTextChild && target.parentNode) {
                    target.parentNode.removeChild(target);
                }
                return { ok: true, view: VIEW };
            }""",
            {
                "selector": selector,
                "dx": dx,
                "dy": dy,
                "useTextChild": use_text_child,
                "touchCount": touch_count,
            },
        )

    def test_tabs_order_and_numeric_shortcuts_1_through_9(self):
        context, page = self._open_deck()
        try:
            tab_order = page.evaluate(
                "() => Array.prototype.slice.call(document.querySelectorAll('#tabs .tab')).map(function(t){ return t.getAttribute('data-v'); })"
            )
            self.assertEqual(tuple(tab_order), EXPECTED_VIEWS)
            self.assertEqual(tuple(page.evaluate("() => getViewOrder()")), EXPECTED_VIEWS)

            for idx, expected in enumerate(EXPECTED_VIEWS, start=1):
                page.keyboard.press(str(idx))
                current = page.evaluate("() => VIEW")
                self.assertEqual(
                    current,
                    expected,
                    f"Key '{idx}' should select '{expected}', got '{current}'",
                )

            # Verify KEYS_ENABLED=false blocks bare digits but Alt+digit still follows #tabs order.
            page.evaluate("() => { KEYS_ENABLED = false; setView('hud'); }")
            page.keyboard.press("6")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")

            for idx, expected in enumerate(EXPECTED_VIEWS, start=1):
                page.keyboard.press(f"Alt+{idx}")
                current = page.evaluate("() => VIEW")
                self.assertEqual(
                    current,
                    expected,
                    f"Alt+{idx} should select '{expected}', got '{current}'",
                )

            # Verify existing non-numeric shortcuts remain intact.
            page.evaluate("() => { KEYS_ENABLED = true; }")
            night_before = page.evaluate("() => NIGHT")
            page.keyboard.press("n")
            self.assertNotEqual(page.evaluate("() => NIGHT"), night_before)

            page.keyboard.press("/")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "block")
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "none")
        finally:
            context.close()

    def test_touch_swipe_cycles_all_nine_views_in_both_directions(self):
        context, page = self._open_deck()
        try:
            page.evaluate("() => setView('hud')")
            seen_forward = [page.evaluate("() => VIEW")]
            for _ in range(len(EXPECTED_VIEWS)):
                res = self._dispatch_swipe(page, "#main", dx=-140)
                self.assertTrue(res["ok"], res)
                seen_forward.append(res["view"])
            self.assertEqual(tuple(seen_forward), EXPECTED_VIEWS + ("hud",))

            seen_backward = [page.evaluate("() => VIEW")]
            for _ in range(len(EXPECTED_VIEWS)):
                res = self._dispatch_swipe(page, "#main", dx=140)
                self.assertTrue(res["ok"], res)
                seen_backward.append(res["view"])
            self.assertEqual(
                tuple(seen_backward),
                ("hud",) + tuple(reversed(EXPECTED_VIEWS[1:])) + ("hud",),
            )
        finally:
            context.close()

    def test_touch_swipe_exclusions_and_edge_cases(self):
        context, page = self._open_deck()
        try:
            # 1. Swiping inside HUD .tbl-scroll (including a nested text node) must not switch views.
            page.evaluate("() => setView('hud')")
            res = self._dispatch_swipe(page, "#v-hud .tbl-scroll", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")

            res = self._dispatch_swipe(page, "#conHead", dx=-160, use_text_child=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")

            # 2. Swiping inside Wi-Fi .tbl-scroll must not switch views.
            page.evaluate("() => setView('wifi')")
            res = self._dispatch_swipe(page, "#v-wifi .tbl-scroll", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "wifi")

            # 3. Swiping inside interactive canvases #field and #graphC must not switch views.
            page.evaluate("() => setView('field')")
            res = self._dispatch_swipe(page, "#field", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "field")

            page.evaluate("() => setView('graph')")
            res = self._dispatch_swipe(page, "#graphC", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "graph")

            # 4. Swiping on range input #tmsl must not switch views.
            page.evaluate("() => { document.getElementById('tmrail').style.display = 'flex'; setView('hud'); }")
            res = self._dispatch_swipe(page, "#tmsl", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")

            # 5. Multi-touch gesture must not switch views.
            page.evaluate("() => setView('hud')")
            res = self._dispatch_swipe(page, "#main", dx=-160, touch_count=2)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")

            # 6. Unknown VIEW (ix === -1) must abort swipe without jumping to hud or fx.
            page.evaluate("() => { VIEW = 'unknown_view'; }")
            res = self._dispatch_swipe(page, "#main", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "unknown_view")

            # 7. Generic horizontally overflowing scroll container must not switch views.
            page.evaluate(
                """() => {
                    setView('hud');
                    var box = document.createElement('div');
                    box.id = 'testHScroll';
                    box.style.cssText = 'width:120px;overflow-x:auto;white-space:nowrap;';
                    var inner = document.createElement('div');
                    inner.id = 'testHScrollInner';
                    inner.style.cssText = 'width:400px;height:20px;';
                    box.appendChild(inner);
                    document.getElementById('v-hud').appendChild(box);
                }"""
            )
            res = self._dispatch_swipe(page, "#testHScrollInner", dx=-160)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")
            page.evaluate(
                "() => { var b = document.getElementById('testHScroll'); if (b && b.parentNode) b.parentNode.removeChild(b); }"
            )

            # 8. Overlay opening between touchstart and touchend must cancel the swipe.
            res = page.evaluate(
                """() => {
                    setView('hud');
                    var target = document.querySelector('#main');
                    var t1 = new Touch({ identifier: 1, target: target, clientX: 300, clientY: 200 });
                    var t2 = new Touch({ identifier: 1, target: target, clientX: 140, clientY: 200 });
                    target.dispatchEvent(new TouchEvent('touchstart', {
                        bubbles: true, cancelable: true,
                        touches: [t1], targetTouches: [t1], changedTouches: [t1]
                    }));
                    document.getElementById('rep').style.display = 'block';
                    target.dispatchEvent(new TouchEvent('touchend', {
                        bubbles: true, cancelable: true,
                        touches: [], targetTouches: [], changedTouches: [t2]
                    }));
                    var v = VIEW;
                    document.getElementById('rep').style.display = 'none';
                    return { ok: true, view: v };
                }"""
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["view"], "hud")
        finally:
            context.close()

        # 9. Presence grid (#presGrid) and open .ovl panels at 960x600 and 360x640.
        for vp in ({"width": 960, "height": 600}, {"width": 360, "height": 640}):
            context, page = self._open_deck(viewport=vp)
            try:
                page.evaluate(
                    """() => {
                        setView('pres');
                        var pg = document.getElementById('presGrid');
                        if (pg && !pg.querySelector('.prow')) {
                            var row = document.createElement('div');
                            row.className = 'prow';
                            row.innerHTML = '<div class="pl">TEST-CONTACT</div><div class="ph">' +
                                new Array(25).join('<i class="ph-hit"><span class="ph-n">3</span></i>') +
                                '</div>';
                            pg.appendChild(row);
                        }
                    }"""
                )
                for sel, use_txt in (("#presGrid", False), ("#presGrid .prow", True)):
                    res = self._dispatch_swipe(page, sel, dx=-160, use_text_child=use_txt)
                    self.assertTrue(res["ok"], (vp, sel, res))
                    self.assertEqual(res["view"], "pres", (vp, sel, res))

                # Swiping on #main outside #presGrid still navigates.
                res = self._dispatch_swipe(page, "#main", dx=-160)
                self.assertTrue(res["ok"], (vp, res))
                self.assertEqual(res["view"], "graph", (vp, res))

                # Every .ovl panel blocks swipes both on the overlay and on #main behind it.
                for ovl_id in ("rep", "drawer", "pal", "opDrawer"):
                    page.evaluate(
                        """(id) => {
                            setView('hud');
                            document.getElementById(id).style.display = 'block';
                        }""",
                        ovl_id,
                    )
                    for sel in (f"#{ovl_id}", "#main"):
                        res = self._dispatch_swipe(page, sel, dx=-160)
                        self.assertTrue(res["ok"], (vp, ovl_id, sel, res))
                        self.assertEqual(res["view"], "hud", (vp, ovl_id, sel, res))
                    page.evaluate(
                        "(id) => { document.getElementById(id).style.display = 'none'; }",
                        ovl_id,
                    )

                # #deckAuthOverlay blocks swipes both on itself and on #main.
                page.evaluate("() => { setView('hud'); showDeckAuthPrompt(); }")
                for sel in ("#deckAuthOverlay", "#main"):
                    res = self._dispatch_swipe(page, sel, dx=-160)
                    self.assertTrue(res["ok"], (vp, "deckAuthOverlay", sel, res))
                    self.assertEqual(res["view"], "hud", (vp, "deckAuthOverlay", sel, res))
            finally:
                context.close()

        # 10. #bootz blocks swipes before dismissal, but allows swipes once morph teardown starts.
        for vp in ({"width": 960, "height": 600}, {"width": 360, "height": 640}):
            context, page = self._open_deck(viewport=vp, dismiss_bootz=False)
            try:
                page.evaluate("() => setView('hud')")
                self.assertTrue(page.evaluate("() => hasActiveSwipeOverlay()"))
                for sel in ("#bootz", "#main"):
                    res = self._dispatch_swipe(page, sel, dx=-160)
                    self.assertTrue(res["ok"], (vp, "bootz", sel, res))
                    self.assertEqual(res["view"], "hud", (vp, "bootz", sel, res))

                # Once #bootz enters morph teardown, swipes on #main are no longer blocked.
                page.evaluate("() => { var bz = document.getElementById('bootz'); if (bz) bz.className = 'morph'; }")
                self.assertFalse(page.evaluate("() => hasActiveSwipeOverlay()"))
                res = self._dispatch_swipe(page, "#main", dx=-160)
                self.assertTrue(res["ok"], (vp, "bootz-morph", res))
                self.assertEqual(res["view"], "wifi", (vp, "bootz-morph", res))
            finally:
                context.close()


if __name__ == "__main__":
    unittest.main()
