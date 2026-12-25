#!/usr/bin/env python3
"""Unit and integration tests for bundled JetBrains Mono font serving and CSS/JS rules."""

import os
import re
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _read_text(rel_path):
    with open(os.path.join(REPO_ROOT, rel_path), "r", encoding="utf-8") as fh:
        return fh.read()


class TestBundledFonts(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_font_endpoints_return_200_woff2(self):
        for font_name in ("JetBrainsMono-Regular.woff2", "JetBrainsMono-Bold.woff2"):
            with self.subTest(font=font_name):
                req = urllib.request.Request(f"{self.base_url}/fonts/{font_name}", method="GET")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "font/woff2")
                    self.assertGreater(len(body), 1000)
                    self.assertEqual(body[:4], b"wOF2")

    def test_index_and_map_declare_both_font_faces(self):
        regular_re = re.compile(
            r"@font-face\s*\{[^}]*font-family\s*:\s*['\"]JetBrains Mono['\"][^}]*"
            r"url\(['\"]/fonts/JetBrainsMono-Regular\.woff2['\"]\)\s*format\(['\"]woff2['\"]\)[^}]*"
            r"font-weight\s*:\s*400[^}]*font-style\s*:\s*normal[^}]*font-display\s*:\s*swap[^}]*\}",
            re.DOTALL,
        )
        bold_re = re.compile(
            r"@font-face\s*\{[^}]*font-family\s*:\s*['\"]JetBrains Mono['\"][^}]*"
            r"url\(['\"]/fonts/JetBrainsMono-Bold\.woff2['\"]\)\s*format\(['\"]woff2['\"]\)[^}]*"
            r"font-weight\s*:\s*700[^}]*font-style\s*:\s*normal[^}]*font-display\s*:\s*swap[^}]*\}",
            re.DOTALL,
        )
        for rel_path in ("deck/index.html", "deck/map_es56.html"):
            with self.subTest(path=rel_path):
                html = _read_text(rel_path)
                self.assertRegex(html, regular_re)
                self.assertRegex(html, bold_re)

    def test_amap_omits_ui_monospace_and_uses_jetbrains_mono(self):
        js = _read_text("deck/amap_es56.js")
        self.assertNotIn("ui-monospace", js)
        self.assertIn(
            "font:0.8125rem/1.45 'JetBrains Mono','SF Mono',SFMono-Regular,Menlo,Consolas,monospace;",
            js,
        )

    def test_index_has_guarded_fonts_ready_canvas_redraw_hook(self):
        html = _read_text("deck/index.html")
        self.assertIn("if(document.fonts&&document.fonts.ready)", html)
        self.assertIn("document.fonts.ready.then(function()", html)
        self.assertIn("spark();", html)
        self.assertIn("timeline(_renderCons||normContacts()", html)
        self.assertIn("renderLte();", html)
        self.assertIn("drawFx2();", html)
        self.assertIn("if(DW)drawDW();", html)
        self.assertIn("if(GN)drawGraph();", html)


if __name__ == "__main__":
    unittest.main()
