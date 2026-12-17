#!/usr/bin/env python3
"""Playwright keyboard, focus-trap, ARIA dialog semantics, and ES5 tests for all five Ghost Deck overlays."""

import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    now = time.time()
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.execute(
        "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("AA:BB:CC:DD:EE:01", "RECON-AP-1", 6, 2437, -58, "WPA2", "Ubiquiti", now - 300, now),
    )
    conn.execute(
        "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("AA:BB:CC:DD:EE:02", "RECON-AP-2", 36, 5180, -64, "WPA3", "Cisco", now - 200, now),
    )
    conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("w:AA:BB:CC:DD:EE:01", now - 120, -60))
    conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("w:AA:BB:CC:DD:EE:01", now - 60, -58))
    conn.commit()
    conn.close()


class TestModalManagerA11y(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_modal_test_")
        cls.db_path = os.path.join(cls.tmpdir, "rf.db")
        _init_test_db(cls.db_path)

        cls.ring_dir = os.path.join(cls.tmpdir, "ring")
        os.makedirs(cls.ring_dir, exist_ok=True)
        cls.acks_file = os.path.join(cls.tmpdir, "acks.json")
        cls.token_file = os.path.join(cls.tmpdir, "deck_token")
        cls.token = "modal-test-token-0123456789abcdef0123456789"
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write(cls.token + "\n")
        os.chmod(cls.token_file, 0o600)

        cls._orig_rfdb = deck_server.RFDB
        cls._orig_ring = deck_server.RING_DIR
        cls._orig_acks = deck_server.ACKS_FILE
        cls._orig_token = deck_server.AUTH_TOKEN
        cls._orig_token_file = deck_server.DECK_TOKEN_FILE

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

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        deck_server.RFDB = cls._orig_rfdb
        deck_server.RING_DIR = cls._orig_ring
        deck_server.ACKS_FILE = cls._orig_acks
        deck_server.AUTH_TOKEN = cls._orig_token
        deck_server.DECK_TOKEN_FILE = cls._orig_token_file

    def _new_authed_page(self):
        context = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        page = context.new_page()
        page.goto(self.base_url + "/", wait_until="domcontentloaded")
        page.wait_for_function("() => typeof window.ModalManager === 'object'")
        # Dismiss boot splash if present
        page.evaluate("() => { var b = document.getElementById('bootz'); if (b && b.parentNode) b.parentNode.removeChild(b); }")
        return context, page

    def test_strict_es5_and_no_dialog_or_inert(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("<dialog", html.lower())
        self.assertNotRegex(html, r"\binert\s*=")
        script_match = re.search(r"<script>([\s\S]*?)</script>", html)
        self.assertIsNotNone(script_match)
        js = script_match.group(1)
        # Check ModalManager block specifically and inline script for ES6+ syntax
        mm_match = re.search(r"var ModalManager=\(function\(\)\{[\s\S]*?window\.ModalManager=ModalManager;", js)
        self.assertIsNotNone(mm_match)
        mm_js = mm_match.group(0)
        self.assertNotRegex(mm_js, r"\b(const|let|class)\b")
        self.assertNotIn("=>", mm_js)
        self.assertNotIn("`", mm_js)

    def test_native_button_close_controls_and_dialog_attributes(self):
        ctx, page = self._new_authed_page()
        try:
            for btn_id in ("repX", "dwX", "palX", "opDrwX"):
                info = page.evaluate(
                    "(id) => { var el = document.getElementById(id); return el ? {tag: el.tagName, type: el.getAttribute('type')} : null; }",
                    btn_id,
                )
                self.assertEqual(info, {"tag": "BUTTON", "type": "button"}, f"{btn_id} must be <button type='button'>")

            for ov_id in ("rep", "drawer", "pal", "opDrawer"):
                meta = page.evaluate(
                    """(id) => {
                        var el = document.getElementById(id);
                        var lblId = el.getAttribute('aria-labelledby');
                        var lblEl = lblId ? document.getElementById(lblId) : null;
                        return {
                            role: el.getAttribute('role'),
                            modal: el.getAttribute('aria-modal'),
                            lblId: lblId,
                            lblText: lblEl ? lblEl.textContent.trim() : ''
                        };
                    }""",
                    ov_id,
                )
                self.assertEqual(meta["role"], "dialog")
                self.assertEqual(meta["modal"], "true")
                self.assertTrue(meta["lblId"])
                self.assertTrue(len(meta["lblText"]) > 0, f"{ov_id} aria-labelledby must point to non-empty title")
        finally:
            ctx.close()

    def test_auth_overlay_dialog_semantics_focus_trap_and_non_dismissible(self):
        ctx, page = self._new_authed_page()
        try:
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay", state="visible")

            meta = page.evaluate(
                """() => {
                    var ov = document.getElementById('deckAuthOverlay');
                    var lblId = ov.getAttribute('aria-labelledby');
                    var lblEl = lblId ? document.getElementById(lblId) : null;
                    var stage = document.getElementById('stage');
                    return {
                        role: ov.getAttribute('role'),
                        modal: ov.getAttribute('aria-modal'),
                        lblId: lblId,
                        lblText: lblEl ? lblEl.textContent.trim() : '',
                        stageHidden: stage ? stage.getAttribute('aria-hidden') : null,
                        activeId: document.activeElement ? document.activeElement.id : null
                    };
                }"""
            )
            self.assertEqual(meta["role"], "dialog")
            self.assertEqual(meta["modal"], "true")
            self.assertEqual(meta["lblId"], "deckAuthTitle")
            self.assertIn("AUTH REQUIRED", meta["lblText"])
            self.assertEqual(meta["stageHidden"], "true")
            self.assertEqual(meta["activeId"], "deckAuthInput")

            # Tab from input -> button -> wraps back to input (never leaks to BODY)
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "deckAuthBtn")
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "deckAuthInput")

            # Shift+Tab from input -> wraps to button
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "deckAuthBtn")

            # Escape must NOT dismiss mandatory auth overlay
            page.keyboard.press("Escape")
            self.assertTrue(page.is_visible("#deckAuthOverlay"))
            self.assertEqual(page.evaluate("() => document.getElementById('stage').getAttribute('aria-hidden')"), "true")
            self.assertIn(page.evaluate("() => document.activeElement.id"), ("deckAuthInput", "deckAuthBtn"))
        finally:
            ctx.close()

    def test_palette_combobox_keyboard_and_escape_focus_restoration(self):
        ctx, page = self._new_authed_page()
        try:
            # Open via #findBtn
            page.focus("#findBtn")
            page.click("#findBtn")
            page.wait_for_selector("#pal", state="visible")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            self.assertEqual(page.evaluate("() => document.getElementById('workspace').getAttribute('aria-hidden')"), "true")
            self.assertEqual(page.evaluate("() => document.getElementById('palI').getAttribute('role')"), "combobox")
            self.assertEqual(page.evaluate("() => document.getElementById('palI').getAttribute('aria-expanded')"), "true")
            self.assertEqual(page.evaluate("() => document.getElementById('palL').getAttribute('role')"), "listbox")

            # Escape closes #pal, removes aria-hidden, and restores focus to #findBtn
            page.keyboard.press("Escape")
            self.assertFalse(page.is_visible("#pal"))
            self.assertIsNone(page.evaluate("() => document.getElementById('workspace').getAttribute('aria-hidden')"))
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "findBtn")

            # Open via '/' shortcut
            page.keyboard.press("/")
            page.wait_for_selector("#pal", state="visible")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            self.assertEqual(page.evaluate("() => document.getElementById('palI').value"), "")

            # Filter to SHIFT REPORT and select via ArrowDown + Enter
            page.fill("#palI", "SHIFT REPORT")
            page.keyboard.press("ArrowDown")
            active_desc = page.evaluate("() => document.getElementById('palI').getAttribute('aria-activedescendant')")
            self.assertEqual(active_desc, "palOpt-0")
            self.assertEqual(
                page.evaluate("(id) => document.getElementById(id).getAttribute('aria-selected')", active_desc),
                "true",
            )
            page.keyboard.press("Enter")
            # #pal closes and #rep opens!
            self.assertFalse(page.is_visible("#pal"))
            page.wait_for_selector("#rep", state="visible")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "repX")

            # Tab traps inside #rep (#repX <-> #repCopy)
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "repCopy")
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "repX")

            # Escape closes #rep and restores focus to #findBtn
            page.keyboard.press("Escape")
            self.assertFalse(page.is_visible("#rep"))
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "findBtn")
        finally:
            ctx.close()

    def test_op_drawer_and_contact_drawer_escape_and_focus_trap(self):
        ctx, page = self._new_authed_page()
        try:
            # Open #opDrawer via #opBtn
            page.focus("#opBtn")
            page.click("#opBtn")
            page.wait_for_selector("#opDrawer", state="visible")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opDrwX")

            # Shift+Tab from first element wraps to last focusable (#opGoBtn)
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opGoBtn")
            # Tab from last wraps back to first (#opDrwX)
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opDrwX")

            # Escape closes #opDrawer and restores focus to #opBtn
            page.keyboard.press("Escape")
            self.assertFalse(page.is_visible("#opDrawer"))
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opBtn")

            # Open #drawer via openDrawer('w:AA:BB:CC:DD:EE:01') with #opBtn focused
            page.focus("#opBtn")
            page.evaluate("() => openDrawer('w:AA:BB:CC:DD:EE:01')")
            page.wait_for_selector("#drawer", state="visible")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "dwX")

            # Tab cycle inside #drawer: dwX -> dwN -> dwNB -> dwS -> dwX
            for expected_id in ("dwN", "dwNB", "dwS", "dwX"):
                page.keyboard.press("Tab")
                self.assertEqual(page.evaluate("() => document.activeElement.id"), expected_id)

            # Escape closes #drawer and restores focus to #opBtn
            page.keyboard.press("Escape")
            self.assertFalse(page.is_visible("#drawer"))
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opBtn")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
