#!/usr/bin/env python3
"""Offline unit and static verification tests for splash portrait fallback, video teardown, and operator roster."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestOperatorListAPI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_op_test_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(self.assets_dir, exist_ok=True)
        for fn in ("operator_hud.png", "operator_rig.png", "operator_splash.mp4", "recon02.png"):
            with open(os.path.join(self.assets_dir, fn), "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")

        self.token = "test-op-token-0123456789abcdef0123456789"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.DECK_DIR = self.tmpdir
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_op_list_excludes_splash_poster_and_preserves_recon01(self):
        status, payload = self._get_json("/api/operator/list")
        self.assertEqual(status, 200)
        items = payload["items"]
        portraits = [it["portrait"] for it in items]
        names = [it["name"] for it in items]

        self.assertNotIn("/assets/operator_rig.png", portraits)
        self.assertNotIn("OPERATOR_RIG", names)
        self.assertNotIn("OPERATOR_HUD", names)

        self.assertIn(
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/operator_splash.mp4",
            },
            items,
        )
        self.assertIn(
            {
                "name": "RECON02",
                "portrait": "/assets/recon02.png",
                "video": "",
            },
            items,
        )
        self.assertEqual(payload["active"]["name"], "RECON01")
        self.assertEqual(payload["active"]["portrait"], "/assets/operator_hud.png")


class TestSplashAndOperatorStaticChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_boot_op_stage_contains_portrait_and_tag(self):
        m = re.search(r'<div id="bootOpStage">(.*?)</div>\s*<canvas id="bootCanvas"', self.html, re.S)
        self.assertIsNotNone(m, "#bootOpStage markup block not found")
        stage = m.group(1)
        self.assertIn('id="bootVid"', stage)
        self.assertRegex(stage, r'<img[^>]*id="bootOpImg"[^>]*style="display:none"')
        self.assertRegex(stage, r'<div[^>]*class="op-tag-tl"[^>]*id="bootOpTag"')
        self.assertIn('id="bootOpStat"', stage)

    def test_done_tears_down_boot_video_and_enterb_no_duplicate_pause(self):
        m = re.search(r'function done\(\)\{(.*?)\}\s*function leave\(\)', self.html, re.S)
        self.assertIsNotNone(m, "done() function not found")
        done_body = m.group(1)
        self.assertIn('$("bootVid")', done_body)
        self.assertIn("bv.pause()", done_body)
        self.assertIn('bv.removeAttribute("src")', done_body)
        self.assertIn("bv.load()", done_body)
        self.assertLess(done_body.index("bv.load()"), done_body.index("removeChild(bz)"))

        eb_m = re.search(r'var eb=\$\("enterB"\);\s*if\(eb\)\{([^\n]+)\}', self.html)
        self.assertIsNotNone(eb_m, "#enterB click listener not found")
        self.assertIn('sfx("lock")', eb_m.group(1))
        self.assertNotIn("bootVid", eb_m.group(1))

    def test_apply_operator_portrait_caching_race_guard_and_es5(self):
        m = re.search(
            r'var OP_STATE=\{[^\n]+\};(.*?)function renderRoster\(\)',
            self.html,
            re.S,
        )
        self.assertIsNotNone(m, "OP_STATE / applyOperator block not found")
        block = m.group(0)

        # No cache busting query parameter
        self.assertNotIn('?t="+Date.now()', block)
        self.assertNotIn("?t='+Date.now()", block)

        # Video teardown on portrait-only switch
        self.assertIn("bv.pause();bv.removeAttribute(\"src\");bv.load();", block)

        # Load sequence & portrait URL tracking + error handling
        self.assertIn("portraitUrl:", block)
        self.assertIn("loadSeq:", block)
        self.assertIn("OP_STATE.portraitUrl!==op.portrait||!OP_STATE.imgReady", block)
        self.assertIn("if(seq!==OP_STATE.loadSeq)return;", block)
        self.assertIn("im.onerror=function()", block)

        # Chrome 56 ES5 compatibility: no let/const/arrow functions
        self.assertNotRegex(block, r'\b(let|const)\b')
        self.assertNotIn("=>", block)

    def test_render_roster_uses_oc_n_class(self):
        m = re.search(r'function renderRoster\(\)\{(.*?)function selectOperator', self.html, re.S)
        self.assertIsNotNone(m, "renderRoster() function not found")
        body = m.group(1)
        self.assertIn('class="oc-n"', body)
        self.assertNotIn('class="op-cn"', body)


if __name__ == "__main__":
    unittest.main()
