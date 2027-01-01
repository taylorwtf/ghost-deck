"""Regression tests for centralized #bootVid teardown and blend layer cleanup."""

import functools
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)

ANDROID_WV_UA = (
    "Mozilla/5.0 (Linux; Android 11; TB-X704V Build/RQ3A.211001.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
    "Chrome/56.0.2924.87 Safari/537.36"
)


def _extract_function_body(src, func_sig):
    start = src.index(func_sig)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


class TestBootVideoTeardownStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_blend_mode_only_on_boot_op_stage(self):
        self.assertIn(
            "#bootOpStage{position:absolute;top:44px;right:72px;width:620px;height:448px;z-index:2;background:transparent;overflow:hidden;pointer-events:none;mix-blend-mode:lighten;",
            self.html,
        )
        self.assertIn(
            "#bootRigCanvas,#bootVid,#bootOpImg{display:block;width:620px;height:520px;background:transparent}",
            self.html,
        )
        self.assertNotIn(
            "#bootRigCanvas,#bootVid,#bootOpImg{display:block;width:620px;height:520px;background:transparent;mix-blend-mode:lighten}",
            self.html,
        )

    def test_centralized_teardown_and_enter_listener(self):
        teardown_body = _extract_function_body(self.html, "function teardownBootVid(release)")
        stop_anim_body = _extract_function_body(self.html, "function stopAnim()")
        done_body = _extract_function_body(self.html, "function done()")
        apply_op_body = _extract_function_body(self.html, "function applyOperator(op)")

        self.assertIn("bv.pause()", teardown_body)
        self.assertIn('bv.removeAttribute("src")', teardown_body)
        self.assertIn("bv.load()", teardown_body)
        self.assertIn("teardownBootVid(true)", stop_anim_body)
        self.assertIn("teardownBootVid(false)", done_body)

        self.assertIn('eb.addEventListener("click",function(){sfx("lock");});', self.html)
        self.assertNotIn(
            'eb.addEventListener("click",function(){sfx("lock");var bv=$("bootVid");',
            self.html,
        )

        for name, body in (
            ("teardownBootVid", teardown_body),
            ("stopAnim", stop_anim_body),
            ("done", done_body),
            ("applyOperator", apply_op_body),
        ):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestBootVideoTeardownBrowser(unittest.TestCase):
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

    def _open_boot_page(self, user_agent=None, extra_init_script=None, custom_routes=None):
        ctx_kwargs = {"viewport": {"width": 1280, "height": 800}}
        if user_agent:
            ctx_kwargs["user_agent"] = user_agent
        ctx = self.browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        if custom_routes:
            custom_routes(page)

        page.add_init_script(
            """
            (function() {
                window.__vidEvents = { pause: 0, load: 0, play: 0, removeSrc: 0, setSrc: [] };
                var origPause = HTMLMediaElement.prototype.pause;
                var origLoad = HTMLMediaElement.prototype.load;
                var origPlay = HTMLMediaElement.prototype.play;
                var origRemoveAttr = Element.prototype.removeAttribute;
                var origSetAttr = Element.prototype.setAttribute;

                HTMLMediaElement.prototype.pause = function() {
                    if (this.id === 'bootVid') window.__vidEvents.pause++;
                    return origPause.apply(this, arguments);
                };
                HTMLMediaElement.prototype.load = function() {
                    if (this.id === 'bootVid') window.__vidEvents.load++;
                    return origLoad.apply(this, arguments);
                };
                HTMLMediaElement.prototype.play = function() {
                    if (this.id === 'bootVid') window.__vidEvents.play++;
                    return origPlay.apply(this, arguments);
                };
                Element.prototype.removeAttribute = function(name) {
                    if (this.id === 'bootVid' && String(name).toLowerCase() === 'src') {
                        window.__vidEvents.removeSrc++;
                    }
                    return origRemoveAttr.apply(this, arguments);
                };
                Element.prototype.setAttribute = function(name, val) {
                    if (this.id === 'bootVid' && String(name).toLowerCase() === 'src') {
                        window.__vidEvents.setSrc.push(String(val));
                    }
                    return origSetAttr.apply(this, arguments);
                };
            })();
            """
        )
        if extra_init_script:
            page.add_init_script(extra_init_script)

        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#bootVid", state="attached", timeout=5000)
        page.evaluate("window.__bootVidRef = document.getElementById('bootVid');")
        page.wait_for_function(
            "() => { var bv = window.__bootVidRef; return !!bv && bv.readyState >= 2 && !bv.paused; }",
            timeout=5000,
        )
        return ctx, page, errors

    def _assert_playing_before_dismiss(self, page):
        before = page.evaluate(
            """() => {
                var bv = window.__bootVidRef;
                return {
                    paused: bv.paused,
                    readyState: bv.readyState,
                    hasSrc: bv.hasAttribute('src')
                };
            }"""
        )
        self.assertFalse(before["paused"], "#bootVid should be playing before dismissal")
        self.assertGreaterEqual(before["readyState"], 2)
        self.assertTrue(before["hasSrc"])

    def _assert_blend_modes(self, page):
        modes = page.evaluate(
            """() => ({
                stage: getComputedStyle(document.getElementById('bootOpStage')).mixBlendMode,
                vid: getComputedStyle(document.getElementById('bootVid')).mixBlendMode,
                img: getComputedStyle(document.getElementById('bootOpImg')).mixBlendMode
            })"""
        )
        self.assertEqual(modes["stage"], "lighten")
        self.assertEqual(modes["vid"], "normal")
        self.assertEqual(modes["img"], "normal")

    def _assert_morph_and_post_removal_teardown(self, page, errors):
        page.wait_for_selector("#bootz.morph", timeout=6000)
        during_morph = page.evaluate(
            """() => {
                var bv = window.__bootVidRef;
                return {
                    paused: bv.paused,
                    pauseCalls: window.__vidEvents.pause
                };
            }"""
        )
        self.assertTrue(during_morph["paused"], "#bootVid must be paused during 440ms morph")
        self.assertGreaterEqual(during_morph["pauseCalls"], 1)

        page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
        after_removal = page.evaluate(
            """() => {
                var bv = window.__bootVidRef;
                return {
                    inDom: !!document.getElementById('bootVid'),
                    paused: bv.paused,
                    hasSrc: bv.hasAttribute('src'),
                    srcAttr: bv.getAttribute('src'),
                    readyState: bv.readyState,
                    removeSrcCalls: window.__vidEvents.removeSrc,
                    loadCalls: window.__vidEvents.load
                };
            }"""
        )
        self.assertFalse(after_removal["inDom"])
        self.assertTrue(after_removal["paused"])
        self.assertFalse(after_removal["hasSrc"])
        self.assertIsNone(after_removal["srcAttr"])
        self.assertEqual(after_removal["readyState"], 0)
        self.assertGreaterEqual(after_removal["removeSrcCalls"], 1)
        self.assertGreaterEqual(after_removal["loadCalls"], 1)
        self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

    def test_enter_button_click_teardown_and_blend_modes(self):
        ctx, page, errors = self._open_boot_page()
        try:
            self._assert_blend_modes(page)
            self._assert_playing_before_dismiss(page)
            page.locator("#enterB").click()
            self._assert_morph_and_post_removal_teardown(page, errors)
        finally:
            ctx.close()

    def test_enter_keydown_teardown(self):
        ctx, page, errors = self._open_boot_page()
        try:
            self._assert_blend_modes(page)
            self._assert_playing_before_dismiss(page)
            page.keyboard.press("Enter")
            self._assert_morph_and_post_removal_teardown(page, errors)
        finally:
            ctx.close()

    def test_android_webview_auto_dismiss_teardown(self):
        ctx, page, errors = self._open_boot_page(user_agent=ANDROID_WV_UA)
        try:
            self._assert_blend_modes(page)
            self._assert_playing_before_dismiss(page)
            self._assert_morph_and_post_removal_teardown(page, errors)
        finally:
            ctx.close()

    def test_late_operator_list_does_not_restart_video_during_morph(self):
        pending_routes = []

        def hold_operator_list(page):
            def handle_op_list(route):
                pending_routes.append(route)

            page.route("**/api/operator/list**", handle_op_list)

        ctx, page, errors = self._open_boot_page(custom_routes=hold_operator_list)
        try:
            page.evaluate("window.__vidEvents.play = 0; window.__vidEvents.setSrc = [];")
            page.locator("#enterB").click()
            page.wait_for_selector("#bootz.morph", timeout=3000)

            self.assertGreaterEqual(len(pending_routes), 1)
            payload = json.dumps(
                {
                    "active": {
                        "name": "RECON02",
                        "video": "/assets/operator_splash.mp4?v=late",
                        "portrait": "/assets/operator_rig.webp?v=rig2",
                        "source": "local",
                    },
                    "items": [],
                    "grok_ready": False,
                }
            )
            while pending_routes:
                pending_routes.pop(0).fulfill(
                    status=200, content_type="application/json", body=payload
                )

            page.wait_for_timeout(120)
            mid_state = page.evaluate(
                """() => ({
                    playCalls: window.__vidEvents.play,
                    setSrc: window.__vidEvents.setSrc,
                    paused: window.__bootVidRef.paused
                })"""
            )
            self.assertEqual(mid_state["playCalls"], 0)
            self.assertEqual(mid_state["setSrc"], [])
            self.assertTrue(mid_state["paused"])

            self._assert_morph_and_post_removal_teardown(page, errors)
        finally:
            ctx.close()

    def test_missing_boot_vid_and_non_video_operator_do_not_error(self):
        ctx, page, errors = self._open_boot_page()
        try:
            page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    if (bv && bv.parentNode) bv.parentNode.removeChild(bv);
                }"""
            )
            page.keyboard.press("Enter")
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            self.assertEqual(errors, [], f"Unexpected page errors when #bootVid missing: {errors}")
        finally:
            ctx.close()

    def test_default_startup_avoids_duplicate_splash_video_reload(self):
        splash_requests = []
        op_list_resolved = []

        def stub_default_operator(page):
            page.on(
                "request",
                lambda req: splash_requests.append(req.url)
                if "operator_splash.mp4" in req.url
                else None,
            )

            def handle_op_list(route):
                op_list_resolved.append(True)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "active": {
                                "id": "default",
                                "name": "RECON01",
                                "video": "/assets/operator_splash.mp4",
                                "portrait": "/assets/operator_hud.webp",
                                "source": "local",
                            },
                            "items": [
                                {
                                    "id": "default",
                                    "name": "RECON01",
                                    "video": "/assets/operator_splash.mp4",
                                    "portrait": "/assets/operator_hud.webp",
                                    "source": "local",
                                }
                            ],
                            "grok_ready": False,
                        }
                    ),
                )

            page.route("**/api/operator/list**", handle_op_list)

        ctx, page, errors = self._open_boot_page(custom_routes=stub_default_operator)
        try:
            page.wait_for_timeout(150)
            self.assertGreaterEqual(len(op_list_resolved), 1)
            state = page.evaluate(
                """() => {
                    var bv = window.__bootVidRef;
                    return {
                        srcAttr: bv.getAttribute('src'),
                        setSrc: window.__vidEvents.setSrc,
                        loadCalls: window.__vidEvents.load
                    };
                }"""
            )
            self.assertEqual(state["srcAttr"], "/assets/operator_splash.mp4")
            self.assertEqual(state["setSrc"], [])
            self.assertEqual(state["loadCalls"], 0)
            self.assertTrue(splash_requests, "Expected initial splash video request")
            for url in splash_requests:
                self.assertNotIn("?v=", url, f"Unexpected query string on splash request: {url}")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_visibilitychange_pauses_and_resumes_boot_vid_safely(self):
        ctx, page, errors = self._open_boot_page()
        try:
            self._assert_playing_before_dismiss(page)

            # 1) Hide tab -> #bootVid pauses
            hidden_state = page.evaluate(
                """() => {
                    window.__mockHidden = true;
                    Object.defineProperty(document, 'hidden', {
                        configurable: true,
                        get: function() { return window.__mockHidden; }
                    });
                    window.__vidEvents.pause = 0;
                    window.__vidEvents.play = 0;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return {
                        paused: window.__bootVidRef.paused,
                        pauseCalls: window.__vidEvents.pause
                    };
                }"""
            )
            self.assertTrue(hidden_state["paused"])
            self.assertGreaterEqual(hidden_state["pauseCalls"], 1)

            # 2) Return to visible while #bootz active -> #bootVid resumes
            visible_state = page.evaluate(
                """() => {
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return {
                        playCalls: window.__vidEvents.play,
                        paused: window.__bootVidRef.paused
                    };
                }"""
            )
            self.assertGreaterEqual(visible_state["playCalls"], 1)
            self.assertFalse(visible_state["paused"])

            # 3) Non-video operator hides #bootVid (display: none) -> visible must NOT resume it
            non_vid_state = page.evaluate(
                """() => {
                    var bv = window.__bootVidRef;
                    bv.pause();
                    bv.style.display = 'none';
                    window.__vidEvents.play = 0;
                    window.__mockHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return {
                        playCalls: window.__vidEvents.play,
                        paused: bv.paused
                    };
                }"""
            )
            self.assertEqual(non_vid_state["playCalls"], 0)
            self.assertTrue(non_vid_state["paused"])

            # 4) Dismiss #bootz -> visible must NOT resume #bootVid during morph or after removal
            page.evaluate("window.__bootVidRef.style.display = 'block';")
            page.locator("#enterB").click()
            page.wait_for_selector("#bootz.morph", timeout=3000)
            morph_vis = page.evaluate(
                """() => {
                    window.__vidEvents.play = 0;
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return {
                        playCalls: window.__vidEvents.play,
                        paused: window.__bootVidRef.paused
                    };
                }"""
            )
            self.assertEqual(morph_vis["playCalls"], 0)
            self.assertTrue(morph_vis["paused"])

            self._assert_morph_and_post_removal_teardown(page, errors)
        finally:
            ctx.close()

    def test_apply_operator_while_hidden_does_not_play_boot_vid(self):
        pending_routes = []

        def hold_operator_list(page):
            page.route("**/api/operator/list**", lambda route: pending_routes.append(route))

        ctx, page, errors = self._open_boot_page(custom_routes=hold_operator_list)
        try:
            page.evaluate(
                """() => {
                    window.__mockHidden = true;
                    Object.defineProperty(document, 'hidden', {
                        configurable: true,
                        get: function() { return window.__mockHidden; }
                    });
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__vidEvents.play = 0;
                }"""
            )
            self.assertGreaterEqual(len(pending_routes), 1)
            payload = json.dumps(
                {
                    "active": {
                        "id": "default",
                        "name": "RECON01",
                        "video": "/assets/operator_splash.mp4",
                        "portrait": "/assets/operator_hud.webp",
                        "source": "local",
                    },
                    "items": [],
                    "grok_ready": False,
                }
            )
            while pending_routes:
                pending_routes.pop(0).fulfill(
                    status=200, content_type="application/json", body=payload
                )
            page.wait_for_timeout(120)
            state = page.evaluate(
                """() => ({
                    playCalls: window.__vidEvents.play,
                    paused: window.__bootVidRef.paused
                })"""
            )
            self.assertEqual(state["playCalls"], 0)
            self.assertTrue(state["paused"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
