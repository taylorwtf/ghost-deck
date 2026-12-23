"""Playwright and ES5 regression tests for two-tap inline confirmation on destructive Deck Controls."""

import json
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

DESTRUCTIVE_ACTIONS = (
    ("baseline", "BASELINE"),
    ("selfpull", "SELF-PULL"),
    ("reload_kiosk", "RELOAD KIOSK"),
    ("guard_toggle", "BATTERY GUARD"),
)
SAFE_ACTIONS = (
    ("decode", "DECODE NOW"),
    ("export", "EXPORT"),
    ("brightness", "BRIGHTNESS +"),
    ("governor", "GOVERNOR CYCLE"),
    ("webhook", "TEST WEBHOOK"),
)


class TestDeckActionConfirmationEs5Guardrails(unittest.TestCase):
    def test_action_confirmation_helpers_are_es5_and_styled(self):
        with open(os.path.join(DECK_DIR, "index.html"), encoding="utf-8") as fh:
            html = fh.read()

        style_start = html.index(".btn{")
        style_end = html.index(".tb{", style_start)
        css_snippet = html[style_start:style_end]
        self.assertIn("font-family:inherit", css_snippet)
        self.assertIn(".armed", css_snippet)

        acts_start = html.index("var ACTS=[")
        acts_end = html.index("function renderFoot(", acts_start)
        acts_snippet = html[acts_start:acts_end]

        self.assertIn("ACT_ARMED", acts_snippet)
        self.assertIn("disarmAct", acts_snippet)
        self.assertIn("armAct", acts_snippet)
        self.assertIn('<button type="button"', acts_snippet)
        self.assertNotIn("window.confirm", acts_snippet)
        self.assertNotIn("confirm(", acts_snippet)

        set_view_start = html.index("function setView(")
        set_view_end = html.index("function connect(", set_view_start)
        set_view_snippet = html[set_view_start:set_view_end]
        self.assertIn("disarmAct", set_view_snippet)

        key_start = html.index('document.addEventListener("keydown",function(ev){')
        key_end = html.index("var swX=null", key_start)
        key_snippet = html[key_start:key_end]
        self.assertIn("disarmAct", key_snippet)

        combined = acts_snippet + "\n" + set_view_snippet + "\n" + key_snippet
        for pattern, label in (
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
        ):
            self.assertIsNone(
                re.search(pattern, combined),
                f"Forbidden post-ES5 syntax in Deck Controls confirmation ({label})",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckActionConfirmation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "deck-action-confirm-test-token-0123456789"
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

    def _open_act_view(self, hold_decode=False):
        context = self.browser.new_context(viewport={"width": 1024, "height": 600})
        page = context.new_page()
        dispatched = []
        pending_decode = []

        def handle_action(route):
            req = route.request
            body = {}
            if req.post_data:
                try:
                    body = json.loads(req.post_data)
                except ValueError:
                    body = {}
            act_name = body.get("action")
            dispatched.append(act_name)
            if hold_decode and act_name == "decode":
                pending_decode.append(route)
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "msg": f"mock-{act_name}"}),
            )

        page.route("**/api/action", handle_action)
        page.route(
            "**/api/actions",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"actions": []}),
            ),
        )
        page.route(
            "**/api/exports",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"exports": [], "returned": 0, "total": 0}),
            ),
        )

        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#actGrid button[data-a]", state="attached", timeout=10000)
        page.evaluate(
            """() => {
                var eb = document.getElementById('enterB');
                if (eb) eb.click();
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                setView('act');
            }"""
        )
        page.wait_for_selector("#v-act.on #actGrid button[data-a='baseline']", timeout=5000)
        return context, page, dispatched, pending_decode

    def test_semantic_buttons_and_warn_classes(self):
        context, page, _, _ = self._open_act_view()
        try:
            controls = page.evaluate(
                """() => Array.prototype.slice.call(document.querySelectorAll('#actGrid [data-a]')).map(function(el) {
                    return {
                        tag: el.tagName,
                        type: el.getAttribute('type'),
                        action: el.getAttribute('data-a'),
                        label: el.getAttribute('data-label'),
                        confirm: el.getAttribute('data-confirm'),
                        hasBtn: el.classList.contains('btn'),
                        hasWarn: el.classList.contains('warn')
                    };
                })"""
            )
            by_action = {c["action"]: c for c in controls}
            self.assertEqual(len(by_action), len(DESTRUCTIVE_ACTIONS) + len(SAFE_ACTIONS))

            for action, label in DESTRUCTIVE_ACTIONS:
                c = by_action[action]
                self.assertEqual(c["tag"], "BUTTON")
                self.assertEqual(c["type"], "button")
                self.assertEqual(c["label"], label)
                self.assertEqual(c["confirm"], "1")
                self.assertTrue(c["hasBtn"])
                self.assertTrue(c["hasWarn"], f"{action} should have .warn class")

            for action, label in SAFE_ACTIONS:
                c = by_action[action]
                self.assertEqual(c["tag"], "BUTTON")
                self.assertEqual(c["type"], "button")
                self.assertEqual(c["label"], label)
                self.assertIsNone(c["confirm"])
                self.assertTrue(c["hasBtn"])
                self.assertFalse(c["hasWarn"], f"{action} should not have .warn class")
        finally:
            context.close()

    def test_destructive_two_tap_arm_and_confirm(self):
        context, page, dispatched, _ = self._open_act_view()
        try:
            for action, label in DESTRUCTIVE_ACTIONS:
                btn = page.locator(f"#actGrid button[data-a='{action}']")
                btn.click()

                # First tap arms without sending POST /api/action
                self.assertEqual(dispatched, [])
                self.assertEqual(btn.text_content(), f"CONFIRM {label}")
                self.assertTrue(
                    page.evaluate(
                        "(a) => document.querySelector('#actGrid [data-a=\"' + a + '\"]').classList.contains('armed')",
                        action,
                    )
                )
                cancel_btn = page.locator("#actGrid button[data-act-cancel='1']")
                self.assertEqual(cancel_btn.count(), 1)
                self.assertEqual(cancel_btn.text_content(), "CANCEL")

                # Second tap disarms and dispatches POST /api/action once
                btn.click()
                page.wait_for_timeout(80)
                self.assertEqual(dispatched, [action])
                self.assertEqual(btn.text_content(), label)
                self.assertEqual(cancel_btn.count(), 0)
                self.assertIsNone(page.evaluate("() => ACT_ARMED"))
                dispatched.clear()
        finally:
            context.close()

    def test_timeout_cancel_switch_escape_view_change_and_disabled(self):
        context, page, dispatched, _ = self._open_act_view()
        try:
            # Default timeout is 5000ms
            self.assertEqual(page.evaluate("() => ACT_ARM_MS"), 5000)

            # 1. Timeout auto-disarms without dispatching
            page.evaluate("() => { ACT_ARM_MS = 140; }")
            baseline_btn = page.locator("#actGrid button[data-a='baseline']")
            baseline_btn.click()
            self.assertEqual(baseline_btn.text_content(), "CONFIRM BASELINE")
            page.wait_for_timeout(260)
            self.assertEqual(baseline_btn.text_content(), "BASELINE")
            self.assertEqual(page.locator("#actGrid button[data-act-cancel='1']").count(), 0)
            self.assertIsNone(page.evaluate("() => ACT_ARMED"))
            self.assertEqual(dispatched, [])

            # Restore generous timeout for interactive cancel tests
            page.evaluate("() => { ACT_ARM_MS = 5000; }")

            # 2. Inline CANCEL button disarms without dispatching
            selfpull_btn = page.locator("#actGrid button[data-a='selfpull']")
            selfpull_btn.click()
            self.assertEqual(selfpull_btn.text_content(), "CONFIRM SELF-PULL")
            page.locator("#actGrid button[data-act-cancel='1']").click()
            self.assertEqual(selfpull_btn.text_content(), "SELF-PULL")
            self.assertEqual(page.locator("#actGrid button[data-act-cancel='1']").count(), 0)
            self.assertEqual(dispatched, [])

            # 3. Arming a different destructive button disarms the first
            reload_btn = page.locator("#actGrid button[data-a='reload_kiosk']")
            guard_btn = page.locator("#actGrid button[data-a='guard_toggle']")
            reload_btn.click()
            self.assertEqual(reload_btn.text_content(), "CONFIRM RELOAD KIOSK")
            guard_btn.click()
            self.assertEqual(reload_btn.text_content(), "RELOAD KIOSK")
            self.assertEqual(guard_btn.text_content(), "CONFIRM BATTERY GUARD")
            self.assertEqual(page.locator("#actGrid button.armed").count(), 1)
            self.assertEqual(page.locator("#actGrid button[data-act-cancel='1']").count(), 1)
            self.assertEqual(dispatched, [])

            # 4. Escape key disarms
            page.keyboard.press("Escape")
            self.assertEqual(guard_btn.text_content(), "BATTERY GUARD")
            self.assertEqual(page.locator("#actGrid button[data-act-cancel='1']").count(), 0)
            self.assertIsNone(page.evaluate("() => ACT_ARMED"))
            self.assertEqual(dispatched, [])

            # 5. Switching away from #v-act via setView() disarms
            baseline_btn.click()
            self.assertEqual(baseline_btn.text_content(), "CONFIRM BASELINE")
            page.evaluate("() => setView('hud')")
            self.assertIsNone(page.evaluate("() => ACT_ARMED"))
            self.assertEqual(baseline_btn.text_content(), "BASELINE")
            self.assertEqual(page.locator("#actGrid button[data-act-cancel='1']").count(), 0)
            self.assertEqual(dispatched, [])

            # 6. Disabled destructive button (aria-disabled="true") cannot arm or dispatch
            page.evaluate("() => setView('act')")
            page.evaluate(
                "() => document.querySelector('#actGrid button[data-a=\"baseline\"]').setAttribute('aria-disabled', 'true')"
            )
            baseline_btn.click(force=True)
            self.assertEqual(baseline_btn.text_content(), "BASELINE")
            self.assertIsNone(page.evaluate("() => ACT_ARMED"))
            self.assertEqual(dispatched, [])
        finally:
            context.close()

    def test_safe_actions_and_btn_export_single_tap_plus_decode_inflight(self):
        context, page, dispatched, pending_decode = self._open_act_view(hold_decode=True)
        try:
            # Non-destructive actions (except decode) fire on single tap
            for action, _ in SAFE_ACTIONS:
                if action == "decode":
                    continue
                page.locator(f"#actGrid button[data-a='{action}']").click()
                page.wait_for_timeout(50)
                self.assertEqual(dispatched[-1], action)

            self.assertEqual(dispatched, ["export", "brightness", "governor", "webhook"])
            dispatched.clear()

            # decode fires on single tap and enforces ACT_INFLIGHT lock while pending
            decode_btn = page.locator("#actGrid button[data-a='decode']")
            decode_btn.click()
            page.wait_for_timeout(50)
            self.assertEqual(decode_btn.text_content(), "DECODING...")
            self.assertEqual(decode_btn.get_attribute("aria-disabled"), "true")
            # Second click while in-flight must be ignored
            decode_btn.click(force=True)
            page.wait_for_timeout(50)
            self.assertEqual(len(pending_decode), 1)
            self.assertEqual(dispatched, ["decode"])
            pending_decode.pop().fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "msg": "decoded"}),
            )
            page.wait_for_timeout(80)
            self.assertEqual(decode_btn.text_content(), "DECODE NOW")
            self.assertIsNone(decode_btn.get_attribute("aria-disabled"))

            # #btnExport keeps single-tap dispatch
            dispatched.clear()
            page.evaluate("() => document.getElementById('btnExport').click()")
            page.wait_for_timeout(60)
            self.assertEqual(dispatched, ["export"])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
