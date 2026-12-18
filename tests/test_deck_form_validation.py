"""Playwright E2E tests for shared ES5 form error helper and inline validation."""

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gnss "
        "(ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ring_manifest "
        "(path TEXT, size INT, sha TEXT, ts REAL)"
    )
    now = time.time()
    conn.execute(
        "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("AA:BB:CC:DD:EE:01", "TEST-AP", 6, 2437, -55, "WPA2", "TEST", now - 60, now),
    )
    conn.execute(
        "INSERT OR REPLACE INTO notes VALUES (?,?)",
        ("wifi:AA:BB:CC:DD:EE:01", "initial note"),
    )
    conn.commit()
    conn.close()


class TestDeckFormValidationStatic(unittest.TestCase):
    def test_helper_is_strict_es5(self):
        with open(os.path.join(DECK_DIR, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(
            r"function _resolveEl\(.*?\n\}\n\n\(function\(\)\{",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "Shared ES5 error helper block not found")
        snippet = m.group(0)
        for forbidden in ("let ", "const ", "=>", "async ", "await ", "`", "?."):
            self.assertNotIn(
                forbidden,
                snippet,
                f"Non-ES5 token {forbidden!r} found in form error helper",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckFormValidationE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_form_e2e_")
        cls.db_path = os.path.join(cls.tmpdir, "rf.db")
        _init_test_db(cls.db_path)

        cls.ring_dir = os.path.join(cls.tmpdir, "ring")
        os.makedirs(cls.ring_dir, exist_ok=True)
        cls.acks_file = os.path.join(cls.tmpdir, "acks.json")
        cls.token_file = os.path.join(cls.tmpdir, "deck_token")
        cls.token = "valid-e2e-test-token-0123456789abcdef"
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write(cls.token + "\n")
        os.chmod(cls.token_file, 0o600)

        cls._orig = {
            "RFDB": deck_server.RFDB,
            "RING_DIR": deck_server.RING_DIR,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }
        deck_server.RFDB = cls.db_path
        deck_server.RING_DIR = cls.ring_dir
        deck_server.ACKS_FILE = cls.acks_file
        deck_server.DECK_TOKEN_FILE = cls.token_file
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls._pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for k, v in cls._orig.items():
            setattr(deck_server, k, v)

    def _new_page(self, authenticated=True):
        context = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        page = context.new_page()
        if not authenticated:
            orig_lb = deck_server.H._client_is_loopback
            deck_server.H._client_is_loopback = lambda self: False
            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded")
            finally:
                deck_server.H._client_is_loopback = orig_lb
        else:
            page.goto(self.base_url + "/", wait_until="domcontentloaded")
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        return context, page

    def test_deck_auth_empty_invalid_and_valid_token(self):
        context, page = self._new_page(authenticated=False)
        try:
            # Wait for 401-triggered auth overlay
            page.wait_for_selector("#deckAuthOverlay", timeout=5000)

            # Reason message from 401 fetch is shown immediately
            initial_err = page.locator("#deckAuthErr").inner_text()
            self.assertIn("401", initial_err)
            self.assertEqual(
                page.locator("#deckAuthErr").get_attribute("role"), "alert"
            )
            self.assertEqual(
                page.locator("#deckAuthInput").get_attribute("aria-required"), "true"
            )

            # Typing clears error, then clearing input and submitting empty triggers required error
            page.fill("#deckAuthInput", "x")
            self.assertEqual(page.locator("#deckAuthErr").inner_text().strip(), "")
            self.assertIsNone(
                page.locator("#deckAuthInput").get_attribute("aria-invalid")
            )

            page.fill("#deckAuthInput", "")
            page.click("#deckAuthBtn")

            audit = page.evaluate(
                """() => {
                var inp = document.getElementById('deckAuthInput');
                var err = document.getElementById('deckAuthErr');
                return {
                    deckAuthHasErrorElement: !!(err && err.getAttribute('role') === 'alert'),
                    deckAuthEmptySubmitShowsError: !!(err && err.textContent.trim().length > 0 && inp.getAttribute('aria-invalid') === 'true'),
                    ariaDescribedBy: inp.getAttribute('aria-describedby'),
                    errText: err ? err.textContent : '',
                    focusedId: document.activeElement ? document.activeElement.id : ''
                };
            }"""
            )
            self.assertTrue(audit["deckAuthHasErrorElement"])
            self.assertTrue(audit["deckAuthEmptySubmitShowsError"])
            self.assertEqual(audit["ariaDescribedBy"], "deckAuthErr")
            self.assertEqual(audit["errText"], "Bearer token is required.")
            self.assertEqual(audit["focusedId"], "deckAuthInput")

            # Submitting an invalid token checks /api/meta and shows 401 error without reload
            nav_count = [0]
            page.on(
                "framenavigated",
                lambda frame: nav_count.__setitem__(0, nav_count[0] + 1),
            )
            page.fill("#deckAuthInput", "wrong-token-value")
            page.click("#deckAuthBtn")
            page.wait_for_function(
                "() => document.getElementById('deckAuthErr').textContent.indexOf('401') !== -1",
                timeout=5000,
            )
            self.assertEqual(nav_count[0], 0)
            self.assertEqual(
                page.locator("#deckAuthInput").get_attribute("aria-invalid"), "true"
            )
            self.assertEqual(
                page.locator("#deckAuthInput").get_attribute("aria-describedby"),
                "deckAuthErr",
            )

            # Submitting the valid token reloads and stores deck_token in sessionStorage
            page.fill("#deckAuthInput", self.token)
            with page.expect_navigation(wait_until="domcontentloaded", timeout=5000):
                page.click("#deckAuthBtn")
            stored = page.evaluate("() => sessionStorage.getItem('deck_token')")
            self.assertEqual(stored, self.token)
        finally:
            context.close()

    def test_op_drawer_validation_and_error_clearing(self):
        context, page = self._new_page(authenticated=True)
        try:
            page.click("#opBtn")
            page.wait_for_selector("#opDrawer", state="visible", timeout=5000)

            self.assertEqual(
                page.locator("#opPrompt").get_attribute("aria-required"), "true"
            )
            self.assertEqual(
                page.locator("#opPromptErr").get_attribute("role"), "alert"
            )
            self.assertEqual(page.locator("#opGenStat").get_attribute("role"), "status")
            self.assertEqual(
                page.locator("#opGenStat").get_attribute("aria-live"), "polite"
            )

            # Empty prompt submit
            page.fill("#opPrompt", "   ")
            page.click("#opGoBtn")
            self.assertEqual(
                page.locator("#opPrompt").get_attribute("aria-invalid"), "true"
            )
            self.assertEqual(
                page.locator("#opPrompt").get_attribute("aria-describedby"),
                "opPromptErr",
            )
            self.assertIn("required", page.locator("#opPromptErr").inner_text().lower())
            self.assertEqual(
                page.evaluate("() => document.activeElement.id"), "opPrompt"
            )

            # Preset chip clears error
            page.locator("#opPresets .op-chip").first.click()
            self.assertIsNone(page.locator("#opPrompt").get_attribute("aria-invalid"))
            self.assertIsNone(
                page.locator("#opPrompt").get_attribute("aria-describedby")
            )
            self.assertEqual(page.locator("#opPromptErr").inner_text().strip(), "")

            # Non-OK HTTP response sets error
            page.route(
                "**/api/operator/generate",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "err": "upstream grok 500"}),
                ),
            )
            page.click("#opGoBtn")
            page.wait_for_function(
                "() => document.getElementById('opPromptErr').textContent.indexOf('upstream grok 500') !== -1",
                timeout=5000,
            )
            self.assertEqual(
                page.locator("#opPrompt").get_attribute("aria-invalid"), "true"
            )

            # Typing clears error
            page.type("#opPrompt", " neon")
            self.assertIsNone(page.locator("#opPrompt").get_attribute("aria-invalid"))
            self.assertEqual(page.locator("#opPromptErr").inner_text().strip(), "")

            # Network error sets error
            page.unroute("**/api/operator/generate")
            page.route("**/api/operator/generate", lambda route: route.abort())
            page.click("#opGoBtn")
            page.wait_for_function(
                "() => document.getElementById('opPromptErr').textContent.toLowerCase().indexOf('network') !== -1",
                timeout=5000,
            )
            self.assertEqual(
                page.locator("#opPrompt").get_attribute("aria-invalid"), "true"
            )
        finally:
            context.close()

    def test_contact_note_drawer_status_check_and_toast_live_region(self):
        context, page = self._new_page(authenticated=True)
        try:
            self.assertEqual(page.locator("#toast").get_attribute("role"), "status")
            self.assertEqual(
                page.locator("#toast").get_attribute("aria-live"), "polite"
            )
            self.assertEqual(
                page.locator("#toast").get_attribute("aria-atomic"), "true"
            )
            self.assertEqual(page.locator("#dwNErr").get_attribute("role"), "alert")

            page.evaluate("openDrawer('wifi:AA:BB:CC:DD:EE:01');")
            page.wait_for_selector("#drawer", state="visible", timeout=5000)

            # Failed HTTP POST should NOT show "note saved" and MUST set inline error
            page.route(
                "**/api/action",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "err": "db locked"}),
                ),
            )
            page.fill("#dwN", "updated note")
            page.click("#dwNB")
            page.wait_for_function(
                "() => document.getElementById('dwNErr').textContent.indexOf('db locked') !== -1",
                timeout=5000,
            )
            self.assertEqual(page.locator("#dwN").get_attribute("aria-invalid"), "true")
            self.assertEqual(
                page.locator("#dwN").get_attribute("aria-describedby"), "dwNErr"
            )
            self.assertNotEqual(
                page.locator("#toast").inner_text().strip(), "note saved"
            )

            # Typing clears error
            page.type("#dwN", "!")
            self.assertIsNone(page.locator("#dwN").get_attribute("aria-invalid"))
            self.assertEqual(page.locator("#dwNErr").inner_text().strip(), "")

            # Real backend POST with empty note deletes note and shows "note saved" toast
            page.unroute("**/api/action")
            page.fill("#dwN", "")
            page.click("#dwNB")
            page.wait_for_function(
                "() => document.getElementById('toast').textContent === 'note saved'",
                timeout=5000,
            )
            self.assertIsNone(page.locator("#dwN").get_attribute("aria-invalid"))
            self.assertEqual(page.locator("#dwNErr").inner_text().strip(), "")

            # Confirm note was deleted in SQLite
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT txt FROM notes WHERE key=?", ("wifi:AA:BB:CC:DD:EE:01",)
            ).fetchone()
            conn.close()
            self.assertIsNone(row)
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
