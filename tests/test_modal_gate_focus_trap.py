"""Regression tests for shared Chrome 56 ES5 modal gate and focus trap across deck and map."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
ASSETS_DIR = os.path.join(DECK_DIR, "assets")
MODAL_GATE_JS = os.path.join(ASSETS_DIR, "modal_gate_es5.js")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
MAP_HTML = os.path.join(DECK_DIR, "map_es56.html")

if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


def _strip_js_comments_and_strings(src):
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == quote:
                    i += 1
                    break
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class TestModalGateStaticAndServer(unittest.TestCase):
    def test_modal_gate_es5_syntax_and_guardrails(self):
        self.assertTrue(os.path.isfile(MODAL_GATE_JS), "deck/assets/modal_gate_es5.js must exist")
        with open(MODAL_GATE_JS, "r", encoding="utf-8") as fh:
            js = fh.read()

        proc = subprocess.run(["node", "--check", MODAL_GATE_JS], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"modal_gate_es5.js failed node --check: {proc.stderr}")

        stripped = _strip_js_comments_and_strings(js)
        for pattern, label in (
            (r"\b(?:let|const|class|async|await)\b", "ES6+ keyword"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\.\.\.", "spread/rest operator"),
            (r"\bResizeObserver\b", "ResizeObserver"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ):
            self.assertIsNone(
                re.search(pattern, stripped),
                f"Forbidden post-ES5 syntax in modal_gate_es5.js ({label})",
            )

        self.assertNotIn("inert", js)
        self.assertNotIn(":focus-visible", js)
        self.assertNotIn("ResizeObserver", js)

        for fn_name in ("pushModalGate", "popModalGate", "isModalGateOpen", "isTopModalGate"):
            self.assertIn(fn_name, js)

    def test_html_files_load_shared_helper_and_keep_es5(self):
        for path in (INDEX_HTML, MAP_HTML):
            with open(path, "r", encoding="utf-8") as fh:
                html = fh.read()
            self.assertIn('<script src="/assets/modal_gate_es5.js"></script>', html)
            self.assertNotIn(":focus-visible", html)

        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            idx_html = fh.read()
        self.assertIn('<div id="enterB" role="button" tabindex="0">ENTER DECK</div>', idx_html)
        self.assertIn("isModalGateOpen()", idx_html)
        self.assertIn("isTopModalGate(bz)", idx_html)
        self.assertIn("popModalGate(bz)", idx_html)

    def test_assets_js_served_unauthenticated_with_utf8_js_mime(self):
        self.assertFalse(deck_server.H._is_protected_path("/assets/modal_gate_es5.js"))

        orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = "modal-gate-server-test-token-0123456789"
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/assets/modal_gate_es5.js")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                ctype = resp.headers.get("Content-Type", "")
                self.assertEqual(ctype, "text/javascript; charset=utf-8")
                self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                body = resp.read().decode("utf-8")
                self.assertIn("pushModalGate", body)
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.AUTH_TOKEN = orig_token


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestModalGatePlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "modal-gate-pw-test-token-0123456789"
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

    def _new_page(self, viewport=(960, 600)):
        ctx = self.browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        return ctx, page, errors

    def test_bootz_blocks_shortcuts_traps_focus_hides_siblings_and_restores(self):
        ctx, page, errors = self._new_page((960, 600))
        try:
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#bootz", timeout=10000)
            page.wait_for_function("() => typeof window.isModalGateOpen === 'function' && window.isModalGateOpen()")

            # Check ARIA semantics on #bootz and sibling isolation (not #stage!)
            aria = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    var st = document.getElementById('stage');
                    var top = document.getElementById('top');
                    var ws = document.getElementById('workspace');
                    var ft = document.getElementById('foot');
                    var eb = document.getElementById('enterB');
                    return {
                        role: bz.getAttribute('role'),
                        modal: bz.getAttribute('aria-modal'),
                        label: bz.getAttribute('aria-label'),
                        stageHidden: st.getAttribute('aria-hidden'),
                        topHidden: top.getAttribute('aria-hidden'),
                        wsHidden: ws.getAttribute('aria-hidden'),
                        footHidden: ft.getAttribute('aria-hidden'),
                        ebRole: eb.getAttribute('role'),
                        ebTab: eb.getAttribute('tabindex'),
                        activeId: document.activeElement ? document.activeElement.id : null
                    };
                }"""
            )
            self.assertEqual(aria["role"], "dialog")
            self.assertEqual(aria["modal"], "true")
            self.assertTrue(bool(aria["label"]))
            self.assertIsNone(aria["stageHidden"], "#stage must NOT have aria-hidden='true' while #bootz is active")
            self.assertEqual(aria["topHidden"], "true")
            self.assertEqual(aria["wsHidden"], "true")
            self.assertEqual(aria["footHidden"], "true")
            self.assertEqual(aria["ebRole"], "button")
            self.assertEqual(aria["ebTab"], "0")
            self.assertEqual(aria["activeId"], "enterB")

            # Pressing shortcuts behind #bootz must not change VIEW, open #pal, or toggle modes
            before_state = page.evaluate("() => ({ view: VIEW, night: NIGHT, eye: EYE, snd: SND })")
            for key in ("2", "3", "/", "n", "e", "s", "[", "]", "l", "Escape"):
                page.keyboard.press(key)
            after_state = page.evaluate(
                """() => ({
                    view: VIEW,
                    night: NIGHT,
                    eye: EYE,
                    snd: SND,
                    palDisplay: document.getElementById('pal').style.display
                })"""
            )
            self.assertEqual(after_state["view"], before_state["view"])
            self.assertEqual(after_state["night"], before_state["night"])
            self.assertEqual(after_state["eye"], before_state["eye"])
            self.assertEqual(after_state["snd"], before_state["snd"])
            self.assertNotEqual(after_state["palDisplay"], "block")

            # Tab and Shift+Tab keep focus on #enterB inside #bootz
            for _ in range(3):
                page.keyboard.press("Tab")
                self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "enterB")
            for _ in range(2):
                page.keyboard.press("Shift+Tab")
                self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "enterB")

            # Stray focusin to background button is pulled back into #bootz
            page.evaluate("() => { var kb = document.getElementById('keysBtn'); if (kb) kb.focus(); }")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "enterB")

            # Pressing Enter dismisses #bootz, restores siblings' aria-hidden, and focuses visible deck landmark
            page.keyboard.press("Enter")
            page.wait_for_function("() => !window.isModalGateOpen()", timeout=3000)
            after_dismiss = page.evaluate(
                """() => ({
                    topHidden: document.getElementById('top').getAttribute('aria-hidden'),
                    wsHidden: document.getElementById('workspace').getAttribute('aria-hidden'),
                    footHidden: document.getElementById('foot').getAttribute('aria-hidden'),
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertIsNone(after_dismiss["topHidden"])
            self.assertIsNone(after_dismiss["wsHidden"])
            self.assertIsNone(after_dismiss["footHidden"])
            self.assertEqual(after_dismiss["activeId"], "v-hud")

            # Wait for morph removal and ensure shortcuts now work
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.keyboard.press("2")
            self.assertEqual(page.evaluate("() => VIEW"), "wifi")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_deck_auth_overlay_blocks_shortcuts_traps_tab_and_keeps_focus_during_verify(self):
        ctx, page, errors = self._new_page((960, 600))
        try:
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#bootz", timeout=10000)
            # Dismiss #bootz first
            page.keyboard.press("Enter")
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            self.assertEqual(page.evaluate("() => VIEW"), "hud")

            # Intercept /api/version to pause verification so we can inspect focus while btn is disabled
            page.route(
                "**/api/version",
                lambda route: route.fulfill(status=401, content_type="application/json", body='{"ok":false}'),
            )

            page.evaluate("() => window.showDeckAuthPrompt('Session expired')")
            page.wait_for_selector("#deckAuthOverlay", timeout=5000)

            # Check ARIA semantics & sibling #stage aria-hidden
            info = page.evaluate(
                """() => {
                    var ov = document.getElementById('deckAuthOverlay');
                    var st = document.getElementById('stage');
                    return {
                        role: ov.getAttribute('role'),
                        modal: ov.getAttribute('aria-modal'),
                        label: ov.getAttribute('aria-label'),
                        stageHidden: st.getAttribute('aria-hidden'),
                        activeId: document.activeElement ? document.activeElement.id : null
                    };
                }"""
            )
            self.assertEqual(info["role"], "dialog")
            self.assertEqual(info["modal"], "true")
            self.assertTrue(bool(info["label"]))
            self.assertEqual(info["stageHidden"], "true")
            self.assertEqual(info["activeId"], "deckAuthInput")

            # Tab moves to #deckAuthBtn
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthBtn")

            # While focused on #deckAuthBtn, '3' must not change VIEW and '/' must not open #pal
            page.keyboard.press("3")
            page.keyboard.press("/")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")
            self.assertNotEqual(page.evaluate("() => document.getElementById('pal').style.display"), "block")

            # Tab wraps back to #deckAuthInput; Shift+Tab wraps back to #deckAuthBtn
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthInput")
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthBtn")

            # Verify focus stays on #deckAuthInput when #deckAuthBtn becomes disabled during verification
            page.unroute("**/api/version")
            pending_routes = []

            def _hold_version(route):
                pending_routes.append(route)

            page.route("**/api/version", _hold_version)
            page.fill("#deckAuthInput", "wrong-token")
            page.focus("#deckAuthBtn")
            page.click("#deckAuthBtn")
            page.wait_for_function("() => document.getElementById('deckAuthBtn').disabled === true", timeout=3000)
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthInput")
            self.assertGreaterEqual(len(pending_routes), 1)
            for r in pending_routes:
                r.fulfill(status=401, content_type="application/json", body='{"ok":false}')
            page.wait_for_function("() => document.getElementById('deckAuthBtn').disabled === false", timeout=5000)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_auth_overlay_above_bootz_enter_submits_auth_without_dismissing_bootz(self):
        ctx, page, errors = self._new_page((960, 600))
        try:
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#bootz", timeout=10000)
            page.wait_for_function("() => window.isTopModalGate(document.getElementById('bootz'))")

            version_calls = []

            def _version_401(route):
                version_calls.append(route.request.url)
                route.fulfill(status=401, content_type="application/json", body='{"ok":false}')

            page.route("**/api/version", _version_401)

            # Open #deckAuthOverlay while #bootz is still visible
            page.evaluate("() => window.showDeckAuthPrompt('Auth required')")
            page.wait_for_selector("#deckAuthOverlay", timeout=5000)

            stack_state = page.evaluate(
                """() => ({
                    authTop: window.isTopModalGate(document.getElementById('deckAuthOverlay')),
                    bootTop: window.isTopModalGate(document.getElementById('bootz')),
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertTrue(stack_state["authTop"])
            self.assertFalse(stack_state["bootTop"])
            self.assertEqual(stack_state["activeId"], "deckAuthInput")

            # Type token and press Enter: submits auth, does NOT dismiss #bootz
            page.fill("#deckAuthInput", "bad-token")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => (document.getElementById('deckAuthErr').textContent || '').indexOf('401') !== -1",
                timeout=5000,
            )
            self.assertGreaterEqual(len(version_calls), 1)

            boot_still_up = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    return !!(bz && bz.parentNode && bz.className !== 'morph');
                }"""
            )
            self.assertTrue(boot_still_up, "Pressing Enter in #deckAuthInput must not dismiss #bootz")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_map_es56_auth_overlay_traps_tab_and_shift_tab_and_keeps_focus_during_verify(self):
        ctx, page, errors = self._new_page((960, 600))
        try:
            page.goto(f"{self.base_url}/map/", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function("() => typeof window.showDeckAuthPrompt === 'function'", timeout=10000)
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay", timeout=5000)

            info = page.evaluate(
                """() => {
                    var ov = document.getElementById('deckAuthOverlay');
                    var root = document.getElementById('amap-root');
                    return {
                        role: ov.getAttribute('role'),
                        modal: ov.getAttribute('aria-modal'),
                        label: ov.getAttribute('aria-label'),
                        rootHidden: root.getAttribute('aria-hidden'),
                        activeId: document.activeElement ? document.activeElement.id : null
                    };
                }"""
            )
            self.assertEqual(info["role"], "dialog")
            self.assertEqual(info["modal"], "true")
            self.assertTrue(bool(info["label"]))
            self.assertEqual(info["rootHidden"], "true")
            self.assertEqual(info["activeId"], "deckAuthInput")

            # Tab from #deckAuthInput -> #deckAuthBtn -> wraps back to #deckAuthInput
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthBtn")
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthInput")

            # Shift+Tab from #deckAuthInput wraps to #deckAuthBtn
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthBtn")

            # Verify focus stays on #deckAuthInput when #deckAuthBtn disables during verification
            pending_routes = []

            def _hold_map_js(route):
                pending_routes.append(route)

            page.route("**/map/apartment-map.js*", _hold_map_js)
            page.fill("#deckAuthInput", "wrong-map-token")
            page.focus("#deckAuthBtn")
            page.click("#deckAuthBtn")
            page.wait_for_function("() => document.getElementById('deckAuthBtn').disabled === true", timeout=3000)
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "deckAuthInput")
            self.assertGreaterEqual(len(pending_routes), 1)
            for r in pending_routes:
                r.fulfill(status=401, content_type="application/json", body='{"ok":false}')
            page.wait_for_function("() => document.getElementById('deckAuthBtn').disabled === false", timeout=5000)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
