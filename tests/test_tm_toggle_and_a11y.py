"""Browser E2E tests for Time Machine #tmBtn toggle, #tmClose dismissal, button semantics, touch targets, and keyboard accessibility."""

import functools
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestTimeMachineToggleAndA11y(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(200)
        page.locator("#enterB").click()
        page.wait_for_timeout(300)
        return ctx, page, errors

    def test_tm_toggle_and_workspace_height_restoration_across_viewports(self):
        viewports = [(1280, 800), (960, 600), (360, 640)]
        for vw, vh in viewports:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh)
                try:
                    before = page.evaluate(
                        """() => {
                            var ws = document.getElementById('workspace').getBoundingClientRect();
                            var rail = document.getElementById('tmrail');
                            var btn = document.getElementById('tmBtn');
                            return {
                                wsTop: ws.top,
                                wsHeight: ws.height,
                                railDisplay: getComputedStyle(rail).display,
                                ariaExpanded: btn.getAttribute('aria-expanded'),
                                hasOn: btn.classList.contains('on')
                            };
                        }"""
                    )
                    self.assertEqual(before["railDisplay"], "none")
                    self.assertEqual(before["ariaExpanded"], "false")
                    self.assertFalse(before["hasOn"])

                    # Open via #tmBtn
                    page.locator("#tmBtn").click()
                    opened = page.evaluate(
                        """() => {
                            var ws = document.getElementById('workspace').getBoundingClientRect();
                            var rail = document.getElementById('tmrail');
                            var railRect = rail.getBoundingClientRect();
                            var btn = document.getElementById('tmBtn');
                            return {
                                wsTop: ws.top,
                                wsHeight: ws.height,
                                railDisplay: getComputedStyle(rail).display,
                                railHeight: railRect.height,
                                ariaExpanded: btn.getAttribute('aria-expanded'),
                                hasOn: btn.classList.contains('on'),
                                docOverflow: document.documentElement.scrollWidth > window.innerWidth + 1
                            };
                        }"""
                    )
                    self.assertEqual(opened["railDisplay"], "flex")
                    self.assertGreater(opened["railHeight"], 20)
                    self.assertEqual(opened["ariaExpanded"], "true")
                    self.assertTrue(opened["hasOn"])
                    self.assertFalse(opened["docOverflow"], f"Horizontal overflow at {vw}x{vh}")

                    # Close via #tmBtn
                    page.locator("#tmBtn").click()
                    closed = page.evaluate(
                        """() => {
                            var ws = document.getElementById('workspace').getBoundingClientRect();
                            var rail = document.getElementById('tmrail');
                            var btn = document.getElementById('tmBtn');
                            return {
                                wsTop: ws.top,
                                wsHeight: ws.height,
                                railDisplay: getComputedStyle(rail).display,
                                ariaExpanded: btn.getAttribute('aria-expanded'),
                                hasOn: btn.classList.contains('on')
                            };
                        }"""
                    )
                    self.assertEqual(closed["railDisplay"], "none")
                    self.assertEqual(closed["ariaExpanded"], "false")
                    self.assertFalse(closed["hasOn"])
                    self.assertAlmostEqual(closed["wsTop"], before["wsTop"], delta=1.5)
                    self.assertAlmostEqual(closed["wsHeight"], before["wsHeight"], delta=1.5)
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()

    def test_touch_target_sizes_on_tablet_mobile_and_desktop(self):
        # Touch viewports (< 1280px): >= 44x44px for #tmpb, #tmlv, #tmClose; >= 44px height for #tmsl
        for vw, vh in ((960, 600), (360, 640)):
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh)
                try:
                    page.locator("#tmBtn").click()
                    rects = page.evaluate(
                        """() => {
                            var ids = ['tmpb', 'tmlv', 'tmClose', 'tmsl'];
                            var out = {};
                            for (var i = 0; i < ids.length; i++) {
                                var r = document.getElementById(ids[i]).getBoundingClientRect();
                                out[ids[i]] = { w: r.width, h: r.height };
                            }
                            return out;
                        }"""
                    )
                    for btn_id in ("tmpb", "tmlv", "tmClose"):
                        self.assertGreaterEqual(rects[btn_id]["w"], 44.0, f"{btn_id} width < 44 at {vw}x{vh}: {rects}")
                        self.assertGreaterEqual(rects[btn_id]["h"], 44.0, f"{btn_id} height < 44 at {vw}x{vh}: {rects}")
                    self.assertGreaterEqual(rects["tmsl"]["h"], 44.0, f"tmsl height < 44 at {vw}x{vh}: {rects}")
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()

        # Desktop viewport (1280x800): >= 28px height
        ctx, page, errors = self._open_deck(1280, 800)
        try:
            page.locator("#tmBtn").click()
            rects = page.evaluate(
                """() => {
                    var ids = ['tmpb', 'tmlv', 'tmClose', 'tmsl'];
                    var out = {};
                    for (var i = 0; i < ids.length; i++) {
                        var r = document.getElementById(ids[i]).getBoundingClientRect();
                        out[ids[i]] = { w: r.width, h: r.height };
                    }
                    return out;
                }"""
            )
            for btn_id in ("tmpb", "tmlv", "tmClose", "tmsl"):
                self.assertGreaterEqual(rects[btn_id]["h"], 28.0, f"{btn_id} height < 28 at 1280x800: {rects}")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_button_semantics_tab_order_focus_rings_and_escape_dismissal(self):
        ctx, page, errors = self._open_deck(1280, 800)
        try:
            semantics = page.evaluate(
                """() => {
                    var ids = ['tmBtn', 'tmpb', 'tmlv', 'tmClose'];
                    var out = {};
                    for (var i = 0; i < ids.length; i++) {
                        var el = document.getElementById(ids[i]);
                        out[ids[i]] = {
                            tag: el.tagName,
                            type: el.getAttribute('type'),
                            tabIndex: el.tabIndex,
                            ariaControls: el.getAttribute('aria-controls'),
                            ariaExpanded: el.getAttribute('aria-expanded'),
                            ariaPressed: el.getAttribute('aria-pressed'),
                            ariaLabel: el.getAttribute('aria-label')
                        };
                    }
                    return out;
                }"""
            )
            for btn_id in ("tmBtn", "tmpb", "tmlv", "tmClose"):
                self.assertEqual(semantics[btn_id]["tag"], "BUTTON")
                self.assertEqual(semantics[btn_id]["type"], "button")
                self.assertEqual(semantics[btn_id]["tabIndex"], 0)
            self.assertEqual(semantics["tmBtn"]["ariaControls"], "tmrail")
            self.assertEqual(semantics["tmBtn"]["ariaExpanded"], "false")
            self.assertEqual(semantics["tmpb"]["ariaPressed"], "false")
            self.assertEqual(semantics["tmClose"]["ariaLabel"], "Close Time Machine")

            # Focus #tmBtn, open with Enter, and Tab through #tmsl -> #tmpb -> #tmlv -> #tmClose
            page.locator("#tmBtn").focus()
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('tmrail')).display"), "flex")

            expected_order = ["tmsl", "tmpb", "tmlv", "tmClose"]
            for expected_id in expected_order:
                page.keyboard.press("Tab")
                info = page.evaluate(
                    """() => {
                        var el = document.activeElement;
                        var cs = getComputedStyle(el);
                        return {
                            id: el ? el.id : null,
                            outlineWidth: cs.outlineWidth,
                            outlineStyle: cs.outlineStyle
                        };
                    }"""
                )
                self.assertEqual(info["id"], expected_id)
                self.assertEqual(info["outlineWidth"], "2px", f"Missing 2px focus outline on #{expected_id}: {info}")
                self.assertNotEqual(info["outlineStyle"], "none")

            # Activate #tmpb via Space, verify aria-pressed="true" and PAUSE text
            page.locator("#tmpb").focus()
            page.keyboard.press("Space")
            play_state = page.evaluate(
                """() => ({
                    play: window.TM.play,
                    text: document.getElementById('tmpb').textContent,
                    pressed: document.getElementById('tmpb').getAttribute('aria-pressed')
                })"""
            )
            self.assertTrue(play_state["play"])
            self.assertEqual(play_state["text"], "PAUSE")
            self.assertEqual(play_state["pressed"], "true")

            # Activate #tmlv via Enter -> resets TM.on to false while keeping #tmrail open
            page.evaluate("() => window.tmSet(30)")
            page.locator("#tmlv").focus()
            page.keyboard.press("Enter")
            live_state = page.evaluate(
                """() => ({
                    on: window.TM.on,
                    play: window.TM.play,
                    railDisp: getComputedStyle(document.getElementById('tmrail')).display,
                    tmBtnExp: document.getElementById('tmBtn').getAttribute('aria-expanded')
                })"""
            )
            self.assertFalse(live_state["on"])
            self.assertFalse(live_state["play"])
            self.assertEqual(live_state["railDisp"], "flex")
            self.assertEqual(live_state["tmBtnExp"], "true")

            # Press Escape while playing -> stops playback, hides #tmrail, restores focus to #tmBtn
            page.evaluate("() => { window.tmSet(45); document.getElementById('tmpb').click(); }")
            page.keyboard.press("Escape")
            after_esc = page.evaluate(
                """() => ({
                    on: window.TM.on,
                    play: window.TM.play,
                    iv: window.TM.iv,
                    railDisp: getComputedStyle(document.getElementById('tmrail')).display,
                    tmBtnExp: document.getElementById('tmBtn').getAttribute('aria-expanded'),
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(
                after_esc,
                {
                    "on": False,
                    "play": False,
                    "iv": None,
                    "railDisp": "none",
                    "tmBtnExp": "false",
                    "activeId": "tmBtn",
                },
            )

            # Open via #tmBtn and close via #tmClose Enter -> restores focus to #tmBtn
            page.locator("#tmBtn").click()
            page.locator("#tmClose").focus()
            page.keyboard.press("Enter")
            after_close = page.evaluate(
                """() => ({
                    railDisp: getComputedStyle(document.getElementById('tmrail')).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(after_close, {"railDisp": "none", "activeId": "tmBtn"})
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_touch_drag_on_tmrail_and_tmsl_does_not_switch_views(self):
        ctx, page, errors = self._open_deck(960, 600)
        try:
            page.locator("#tmBtn").click()
            res = page.evaluate(
                """() => {
                    setView('hud');
                    function swipe(selector) {
                        var target = document.querySelector(selector);
                        var rect = target.getBoundingClientRect();
                        var x0 = rect.left + 20, y0 = rect.top + rect.height / 2;
                        var t0 = { clientX: x0, clientY: y0 };
                        var t1 = { clientX: x0 - 140, clientY: y0 };
                        var sEv = new Event('touchstart', { bubbles: true, cancelable: true });
                        sEv.touches = [t0];
                        sEv.changedTouches = [t0];
                        target.dispatchEvent(sEv);
                        var eEv = new Event('touchend', { bubbles: true, cancelable: true });
                        eEv.touches = [];
                        eEv.changedTouches = [t1];
                        target.dispatchEvent(eEv);
                        return VIEW;
                    }
                    var vRail = swipe('#tmrail');
                    var vLbl = swipe('#tmlbl');
                    var vSlider = swipe('#tmsl');
                    // Updating #tmsl value triggers replay without switching views
                    var sl = document.getElementById('tmsl');
                    sl.value = '60';
                    sl.oninput.call(sl);
                    return {
                        vRail: vRail,
                        vLbl: vLbl,
                        vSlider: vSlider,
                        viewAfterScrub: VIEW,
                        tmOn: TM.on,
                        tmMin: tmMinAgo()
                    };
                }"""
            )
            self.assertEqual(res["vRail"], "hud")
            self.assertEqual(res["vLbl"], "hud")
            self.assertEqual(res["vSlider"], "hud")
            self.assertEqual(res["viewAfterScrub"], "hud")
            self.assertTrue(res["tmOn"])
            self.assertEqual(res["tmMin"], 60)
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
