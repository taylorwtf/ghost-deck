import http.server
import json
import os
import socketserver
import threading
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")


class _MockDeckState:
    def __init__(self):
        self.require_auth = False
        self.token = "test-token"


class _MockDeckServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, state):
        self.deck_state = state
        super().__init__(server_address, handler_cls)


class _MockDeckHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(DECK_DIR, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return

        if path.startswith("/api/"):
            st = self.server.deck_state
            if st.require_auth:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {st.token}":
                    self._send(401, json.dumps({"err": "unauthorized"}))
                    return
            if path == "/api/stage2":
                self._send(200, json.dumps({
                    "state": {"lte": "STANDBY", "wifi": "OK", "ble": "OK", "gnss": "STANDBY"},
                    "watchdog": {"alerts": []},
                    "wifi": [],
                    "ring": [],
                    "cells_n": 0,
                    "gnss_n": 0,
                }))
            elif path == "/api/wifi":
                self._send(200, json.dumps([]))
            elif path == "/api/insights":
                self._send(200, json.dumps({
                    "contacts": {}, "arrivals": [], "approaching": [], "receding": []
                }))
            elif path == "/api/meta":
                self._send(200, json.dumps({"watch": [], "occ": {}, "presence_1h": 0}))
            elif path in ("/api/hist", "/api/hists", "/api/estate"):
                self._send(200, json.dumps({}))
            elif path == "/api/exports":
                self._send(200, json.dumps({"exports": []}))
            elif path == "/api/operators":
                self._send(200, json.dumps({"operators": []}))
            else:
                self._send(200, json.dumps({}))
            return

        # Serve static assets if present, else 404
        rel = path.lstrip("/")
        full = os.path.normpath(os.path.join(DECK_DIR, rel))
        if full.startswith(DECK_DIR) and os.path.isfile(full):
            ctype = "application/octet-stream"
            if full.endswith(".woff2"):
                ctype = "font/woff2"
            elif full.endswith(".png"):
                ctype = "image/png"
            elif full.endswith(".mp4"):
                ctype = "video/mp4"
            elif full.endswith(".js"):
                ctype = "application/javascript"
            with open(full, "rb") as f:
                self._send(200, f.read(), ctype)
            return
        self._send(404, "not found", "text/plain")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestKeyboardShortcuts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = _MockDeckState()
        cls.server = _MockDeckServer(("127.0.0.1", 0), _MockDeckHandler, cls.state)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True, args=["--no-sandbox"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.state.require_auth = False
        self.context = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        self.page = self.context.new_page()
        self.page_errors = []
        self.page.on("pageerror", lambda err: self.page_errors.append(str(err)))

    def tearDown(self):
        self.context.close()

    def _open_deck(self):
        self.page.goto(self.base_url, wait_until="domcontentloaded")
        self.page.wait_for_selector("#keysBtn")
        # Hide boot splash if present so interactions are immediate
        self.page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
        if not self.state.require_auth:
            self.page.evaluate("if(!M && typeof poll==='function') poll();")
            self.page.wait_for_function("() => Boolean(window.M)")

    def test_auth_input_guards_shortcuts_and_submits_on_enter(self):
        self.state.require_auth = True
        self._open_deck()
        self.page.evaluate("window.showDeckAuthPrompt()")
        self.page.wait_for_selector("#deckAuthInput")
        self.page.focus("#deckAuthInput")

        self.page.keyboard.type("abc/123")
        self.page.keyboard.press("2")

        val = self.page.eval_on_selector("#deckAuthInput", "el => el.value")
        self.assertEqual(val, "abc/1232")
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "deckAuthInput")
        self.assertNotEqual(self.page.evaluate("getComputedStyle(document.getElementById('pal')).display"), "block")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")

        # Verify Enter submission still works
        self.page.fill("#deckAuthInput", self.state.token)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            self.page.keyboard.press("Enter")
        self.assertEqual(self.page.evaluate("sessionStorage.getItem('deck_token')"), self.state.token)
        self.assertIsNone(self.page.query_selector("#deckAuthOverlay"))
        self.assertEqual(self.page_errors, [])

    def test_editable_controls_guard_shortcuts_and_escape_works(self):
        self._open_deck()

        # Open Operator Studio drawer and test #opPrompt, #opName, #opKey
        self.page.click("#opBtn")
        self.page.wait_for_selector("#opPrompt")
        for sel in ("#opPrompt", "#opName", "#opKey"):
            self.page.focus(sel)
            self.page.keyboard.type("abc/123")
            self.page.keyboard.press("2")
            self.assertEqual(self.page.eval_on_selector(sel, "el => el.value"), "abc/1232")
            self.assertEqual(self.page.evaluate("VIEW"), "hud")
            self.assertNotEqual(self.page.evaluate("document.getElementById('pal').style.display"), "block")
        self.page.click("#opDrwX")

        # Test SELECT and contentEditable elements
        self.page.evaluate("""() => {
            var s = document.createElement('select');
            s.id = 'testSelect';
            s.innerHTML = '<option value="a">A</option><option value="b">B</option>';
            document.body.appendChild(s);
            var ce = document.createElement('div');
            ce.id = 'testCE';
            ce.setAttribute('contenteditable', 'true');
            document.body.appendChild(ce);
        }""")
        for sel in ("#testSelect", "#testCE"):
            self.page.focus(sel)
            self.page.keyboard.press("/")
            self.page.keyboard.press("2")
            self.assertEqual(self.page.evaluate("VIEW"), "hud")
            self.assertNotEqual(self.page.evaluate("document.getElementById('pal').style.display"), "block")

        # Focus body, press '/' to open #pal, verify '/' didn't leak into #palI, type, then Escape closes #pal
        self.page.evaluate("document.activeElement && document.activeElement.blur()")
        self.page.keyboard.press("/")
        self.assertEqual(self.page.evaluate("document.getElementById('pal').style.display"), "block")
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "palI")
        self.assertEqual(self.page.eval_on_selector("#palI", "el => el.value"), "")
        self.page.keyboard.type("abc/1232")
        self.assertEqual(self.page.eval_on_selector("#palI", "el => el.value"), "abc/1232")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.page.keyboard.press("Escape")
        self.assertEqual(self.page.evaluate("document.getElementById('pal').style.display"), "none")
        self.assertEqual(self.page_errors, [])

    def test_keys_toggle_persistence_ctrl_meta_ignore_and_alt_fallback(self):
        self._open_deck()

        tag = self.page.eval_on_selector("#keysBtn", "el => el.tagName")
        self.assertEqual(tag, "BUTTON")
        self.assertEqual(self.page.get_attribute("#keysBtn", "aria-pressed"), "true")
        self.assertIn("on", self.page.get_attribute("#keysBtn", "class").split())

        # Bare '2' works when enabled
        self.page.keyboard.press("2")
        self.assertEqual(self.page.evaluate("VIEW"), "wifi")
        self.page.keyboard.press("1")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")

        # Ctrl+2 and Meta+2 are ignored
        self.page.keyboard.press("Control+2")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.page.keyboard.press("Meta+2")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")

        # Toggle #keysBtn OFF
        self.page.click("#keysBtn")
        self.assertEqual(self.page.get_attribute("#keysBtn", "aria-pressed"), "false")
        self.assertNotIn("on", self.page.get_attribute("#keysBtn", "class").split())
        self.assertEqual(self.page.evaluate("localStorage.getItem('deck_single_keys')"), "0")

        # Reload and verify persistence
        self._open_deck()
        self.assertEqual(self.page.get_attribute("#keysBtn", "aria-pressed"), "false")
        self.assertNotIn("on", self.page.get_attribute("#keysBtn", "class").split())

        # Bare single-character shortcuts must be ignored when disabled
        for k in ("2", "/", "n", "e", "s", "[", "l"):
            self.page.keyboard.press(k)
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.assertNotEqual(self.page.evaluate("document.getElementById('pal').style.display"), "block")
        self.assertEqual(self.page.evaluate("NIGHT"), False)
        self.assertEqual(self.page.evaluate("EYE"), False)
        self.assertEqual(self.page.evaluate("SND"), True)
        self.assertEqual(self.page.evaluate("TM.on"), False)

        # Alt+2 switches to wifi; Alt+/ opens palette
        self.page.keyboard.press("Alt+2")
        self.assertEqual(self.page.evaluate("VIEW"), "wifi")
        self.page.keyboard.press("Alt+1")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.page.keyboard.press("Alt+/")
        self.assertEqual(self.page.evaluate("document.getElementById('pal').style.display"), "block")
        self.page.keyboard.press("Escape")
        self.assertEqual(self.page.evaluate("document.getElementById('pal').style.display"), "none")
        self.assertEqual(self.page_errors, [])

    def test_function_valued_time_machine_shortcuts(self):
        self._open_deck()
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.assertEqual(self.page.evaluate("TM.on"), False)

        # '[' invokes tmSet rather than setView(fn)
        self.page.keyboard.press("[")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.assertEqual(self.page.evaluate("TM.on"), True)
        self.assertEqual(self.page.evaluate("document.getElementById('tmrail').style.display"), "flex")
        tmv_after_open = self.page.text_content("#tmv")
        self.assertTrue(tmv_after_open.startswith("REPLAY -"), f"unexpected #tmv: {tmv_after_open}")

        # ']' steps forward 5m
        self.page.keyboard.press("]")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        tmv_after_close = self.page.text_content("#tmv")
        self.assertTrue(tmv_after_close.startswith("REPLAY -"), f"unexpected #tmv: {tmv_after_close}")
        self.assertNotEqual(tmv_after_open, tmv_after_close)

        # 'l' invokes tmLive rather than setView(tmLive)
        self.page.keyboard.press("l")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.assertEqual(self.page.evaluate("TM.on"), False)
        self.assertEqual(self.page.text_content("#tmv"), "LIVE")
        self.assertEqual(self.page_errors, [])

    def test_restricted_localstorage_does_not_throw(self):
        self.page.add_init_script("""
            (function() {
                var origGet = Storage.prototype.getItem;
                var origSet = Storage.prototype.setItem;
                Storage.prototype.getItem = function(k) {
                    if (k === 'deck_single_keys') throw new Error('SecurityError: storage blocked');
                    return origGet.call(this, k);
                };
                Storage.prototype.setItem = function(k, v) {
                    if (k === 'deck_single_keys') throw new Error('SecurityError: storage blocked');
                    return origSet.call(this, k, v);
                };
            })();
        """)
        self._open_deck()
        self.assertEqual(self.page.get_attribute("#keysBtn", "aria-pressed"), "true")
        self.page.click("#keysBtn")
        self.assertEqual(self.page.get_attribute("#keysBtn", "aria-pressed"), "false")
        self.page.keyboard.press("2")
        self.assertEqual(self.page.evaluate("VIEW"), "hud")
        self.page.keyboard.press("Alt+2")
        self.assertEqual(self.page.evaluate("VIEW"), "wifi")
        self.assertEqual(self.page_errors, [])


if __name__ == "__main__":
    unittest.main()
