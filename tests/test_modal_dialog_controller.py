#!/usr/bin/env python3
"""Playwright and ES5 regression tests for the shared Ghost Deck modal dialog controller."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None


class TestModalDialogStaticAndEs5(unittest.TestCase):
    def test_overlay_markup_uses_dialog_aria_modal_and_labelledby(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        expected = {
            "rep": "repTitle",
            "drawer": "dwT",
            "pal": "palTitle",
            "opDrawer": "opDrwTitle",
        }
        for oid, title_id in expected.items():
            tag_m = re.search(rf'<div\s+id="{oid}"[^>]*>', html)
            self.assertIsNotNone(tag_m, f"Missing overlay element #{oid}")
            tag = tag_m.group(0)
            self.assertIn('role="dialog"', tag, f"#{oid} must declare role='dialog'")
            self.assertIn('aria-modal="true"', tag, f"#{oid} must declare aria-modal='true'")
            self.assertIn(
                f'aria-labelledby="{title_id}"',
                tag,
                f"#{oid} must declare aria-labelledby='{title_id}'",
            )
            self.assertNotIn('role="region"', tag, f"#{oid} must not declare role='region'")
            self.assertRegex(
                html,
                rf'<span\s+id="{title_id}"[^>]*>[^<]+</span>',
                f"Heading span #{title_id} missing for #{oid}",
            )

    def test_modal_controller_is_strict_es5_and_script_parses(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        start = html.index("/* Shared ES5 modal dialog controller:")
        end = html.index("/* Shared ES5 A11Y helpers:", start)
        snippet = html[start:end]

        for pattern, label in (
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"`", "template literal"),
            (r"\.\.\.", "spread/rest"),
        ):
            self.assertIsNone(
                re.search(pattern, snippet),
                f"Forbidden post-ES5 syntax in modal controller ({label})",
            )

        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S)
        self.assertTrue(scripts, "Expected inline <script> blocks in deck/index.html")
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script)
                tf_path = tf.name
            try:
                proc = subprocess.run(["node", "--check", tf_path], capture_output=True, text=True, check=False)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Inline script #{idx} failed syntax check:\n{proc.stderr}",
                )
            finally:
                os.unlink(tf_path)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestModalDialogControllerPlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "modal-dialog-test-token-0123456789"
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

    def _open_deck(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # Mock /api/contact so #drawer opens deterministically without needing live rf.db rows.
        def handle_contact(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "key": "w:aa:bb:cc:dd:ee:01",
                        "facts": {
                            "ssid": "GHOST-NET",
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "mhz": 2437,
                            "chan": 6,
                            "rssi": -54,
                            "cipher": "WPA2",
                        },
                        "active_days_7d": 3,
                        "note": "Test contact",
                        "watch": False,
                        "hist": [[1700000000, -58], [1700000060, -54]],
                    }
                ),
            )

        page.route("**/api/contact*", handle_contact)
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }"""
        )
        page.wait_for_timeout(120)
        return context, page

    def _assert_dialog_semantics_and_trap(self, page, dialog_id, expected_initial_focus_id):
        info = page.evaluate(
            """(id) => {
                var el = document.getElementById(id);
                var lblId = el ? el.getAttribute('aria-labelledby') : null;
                var lblEl = lblId ? document.getElementById(lblId) : null;
                var active = document.activeElement;
                var bd = document.getElementById('ovlBackdrop');
                return {
                    display: el ? getComputedStyle(el).display : null,
                    role: el ? el.getAttribute('role') : null,
                    ariaModal: el ? el.getAttribute('aria-modal') : null,
                    ariaLabelledBy: lblId,
                    labelText: lblEl ? lblEl.textContent.trim() : '',
                    activeId: active ? active.id : null,
                    activeInside: !!(el && active && el.contains(active)),
                    backdropDisplay: bd ? getComputedStyle(bd).display : null
                };
            }""",
            dialog_id,
        )
        self.assertEqual(info["display"], "block", f"#{dialog_id} should be visible: {info}")
        self.assertEqual(info["role"], "dialog", f"#{dialog_id} role mismatch: {info}")
        self.assertEqual(info["ariaModal"], "true", f"#{dialog_id} aria-modal mismatch: {info}")
        self.assertTrue(info["ariaLabelledBy"], f"#{dialog_id} missing aria-labelledby: {info}")
        self.assertTrue(info["labelText"], f"#{dialog_id} aria-labelledby target has empty text: {info}")
        self.assertTrue(info["activeInside"], f"Initial focus must be inside #{dialog_id}: {info}")
        self.assertEqual(
            info["activeId"],
            expected_initial_focus_id,
            f"Expected initial focus on #{expected_initial_focus_id} in #{dialog_id}: {info}",
        )
        self.assertEqual(info["backdropDisplay"], "block", f"Backdrop should be visible for #{dialog_id}")

        # Press Tab forward several times and verify focus never leaves the dialog.
        seen_forward = set()
        for step in range(12):
            page.keyboard.press("Tab")
            state = page.evaluate(
                """(id) => {
                    var el = document.getElementById(id);
                    var a = document.activeElement;
                    return {
                        inside: !!(el && a && el.contains(a)),
                        activeId: a ? a.id : '',
                        activeTag: a ? a.tagName : ''
                    };
                }""",
                dialog_id,
            )
            self.assertTrue(
                state["inside"],
                f"Forward Tab step {step} escaped #{dialog_id} to {state}",
            )
            seen_forward.add((state["activeId"], state["activeTag"]))

        # Press Shift+Tab backward several times and verify focus never leaves the dialog.
        for step in range(12):
            page.keyboard.press("Shift+Tab")
            state = page.evaluate(
                """(id) => {
                    var el = document.getElementById(id);
                    var a = document.activeElement;
                    return {
                        inside: !!(el && a && el.contains(a)),
                        activeId: a ? a.id : '',
                        activeTag: a ? a.tagName : ''
                    };
                }""",
                dialog_id,
            )
            self.assertTrue(
                state["inside"],
                f"Shift+Tab step {step} escaped #{dialog_id} to {state}",
            )
        self.assertGreaterEqual(len(seen_forward), 2, f"Expected multiple focusable stops in #{dialog_id}")

    def test_all_four_dialogs_semantics_focus_trap_and_escape_restore(self):
        context, page = self._open_deck()
        try:
            # 1. #pal via #findBtn click
            page.focus("#findBtn")
            page.click("#findBtn")
            self._assert_dialog_semantics_and_trap(page, "pal", "palI")
            page.keyboard.press("Escape")
            res = page.evaluate(
                """() => ({
                    display: getComputedStyle(document.getElementById('pal')).display,
                    backdrop: getComputedStyle(document.getElementById('ovlBackdrop')).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(res["display"], "none")
            self.assertEqual(res["backdrop"], "none")
            self.assertEqual(res["activeId"], "findBtn")

            # 2. #opDrawer via #opBtn click
            page.focus("#opBtn")
            page.click("#opBtn")
            self._assert_dialog_semantics_and_trap(page, "opDrawer", "opDrwX")
            page.keyboard.press("Escape")
            res = page.evaluate(
                """() => ({
                    display: getComputedStyle(document.getElementById('opDrawer')).display,
                    backdrop: getComputedStyle(document.getElementById('ovlBackdrop')).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(res["display"], "none")
            self.assertEqual(res["backdrop"], "none")
            self.assertEqual(res["activeId"], "opBtn")

            # 3. #rep via openReport() while #keysBtn is focused
            page.focus("#keysBtn")
            page.evaluate("() => openReport()")
            self._assert_dialog_semantics_and_trap(page, "rep", "repX")
            page.keyboard.press("Escape")
            res = page.evaluate(
                """() => ({
                    display: getComputedStyle(document.getElementById('rep')).display,
                    backdrop: getComputedStyle(document.getElementById('ovlBackdrop')).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(res["display"], "none", "Escape must close #rep")
            self.assertEqual(res["backdrop"], "none")
            self.assertEqual(res["activeId"], "keysBtn")

            # 4. #drawer via openDrawer() while #opGenBtn is focused
            page.focus("#opGenBtn")
            page.evaluate("() => openDrawer('w:aa:bb:cc:dd:ee:01')")
            page.wait_for_function(
                "() => getComputedStyle(document.getElementById('drawer')).display === 'block'",
                timeout=5000,
            )
            self._assert_dialog_semantics_and_trap(page, "drawer", "dwX")
            page.keyboard.press("Escape")
            res = page.evaluate(
                """() => ({
                    display: getComputedStyle(document.getElementById('drawer')).display,
                    backdrop: getComputedStyle(document.getElementById('ovlBackdrop')).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(res["display"], "none")
            self.assertEqual(res["backdrop"], "none")
            self.assertEqual(res["activeId"], "opGenBtn")
        finally:
            context.close()

    def test_close_button_and_backdrop_click_restore_focus(self):
        context, page = self._open_deck()
        try:
            # Close #pal via .x button (#palX)
            page.focus("#findBtn")
            page.click("#findBtn")
            page.click("#palX")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('pal')).display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "findBtn")

            # Close #rep via #ovlBackdrop click (click left side outside the right-aligned dialog)
            page.focus("#keysBtn")
            page.evaluate("() => openReport()")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('rep')).display"), "block")
            page.mouse.click(120, 400)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('rep')).display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "keysBtn")

            # Open #pal via '/' shortcut, launch SHIFT REPORT -> #rep, press Escape -> restores #opBtn
            page.focus("#opBtn")
            page.keyboard.press("/")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "palI")
            page.fill("#palI", "SHIFT REPORT")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('pal')).display"), "none")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('rep')).display"), "block")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "repX")
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('rep')).display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "opBtn")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
