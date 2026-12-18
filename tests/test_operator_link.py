#!/usr/bin/env python3
"""Regression tests for operator splash markup, source tagging, and drawOpRig freshness/rAF gating."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestOperatorLinkMarkupAndJS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def _extract_operator_iife(self):
        marker = "// ================= NG12-NG15: OPERATOR RIG"
        idx = self.html.find(marker)
        self.assertGreater(idx, -1, "Operator IIFE section not found in deck/index.html")
        end = self.html.find("</script>", idx)
        self.assertGreater(end, idx, "Closing </script> not found after operator IIFE")
        return self.html[idx:end]

    def test_boot_stage_contains_boot_op_img_and_tag(self):
        m = re.search(r'<div id="bootOpStage">(.*?)</div>\s*<canvas id="bootCanvas"', self.html, re.S)
        self.assertIsNotNone(m, "#bootOpStage container not found")
        stage = m.group(1)
        self.assertIn('id="bootVid"', stage)
        self.assertIn('id="bootOpImg"', stage)
        self.assertRegex(stage, r'<img[^>]*id="bootOpImg"[^>]*style="display:none"')
        self.assertRegex(stage, r'<div[^>]*class="op-tag-tl"[^>]*id="bootOpTag"')
        self.assertIn('id="bootOpStat"', stage)

    def test_apply_operator_guards_media_independently(self):
        iife = self._extract_operator_iife()
        m = re.search(r"function applyOperator\(op\)\{(.*?)\n \}", iife, re.S)
        self.assertIsNotNone(m, "applyOperator function not found")
        body = m.group(1)
        self.assertNotIn("if(bv&&bi)", body, "applyOperator must guard #bootVid and #bootOpImg independently")
        self.assertIn("if(bi)", body)
        self.assertIn("if(bv)", body)

    def test_select_operator_sends_item_source(self):
        iife = self._extract_operator_iife()
        m = re.search(r"function selectOperator\(it\)\{(.*?)\n \}", iife, re.S)
        self.assertIsNotNone(m, "selectOperator function not found")
        body = m.group(1)
        self.assertNotIn('it.video?"local":"grok"', body)
        self.assertIn("it.source", body)

    def test_draw_op_rig_raf_and_freshness_guards(self):
        iife = self._extract_operator_iife()
        m = re.search(r"function drawOpRig\(\)\{(.*?)\n \}", iife, re.S)
        self.assertIsNotNone(m, "drawOpRig function not found")
        body = m.group(1)

        view_idx = body.find('if(VIEW!=="hud")')
        raf_idx = body.find("requestAnimationFrame(drawOpRig)")
        self.assertGreater(view_idx, -1, 'drawOpRig must check VIEW !== "hud"')
        self.assertGreater(raf_idx, -1, "drawOpRig must schedule requestAnimationFrame(drawOpRig)")
        self.assertLess(view_idx, raf_idx, "requestAnimationFrame must be scheduled after VIEW !== 'hud' check")

        self.assertIn("IS_CACHED", body)
        self.assertIn("lastMsg", body)
        self.assertIn("staleSec>20", body)
        self.assertIn("CACHED FEED", body)
        self.assertIn("LINK DOWN", body)

        # Verify setView restarts drawOpRig on return to HUD
        sv = re.search(r"function setView\(v\)\{(.*?)\n\}", self.html, re.S)
        self.assertIsNotNone(sv, "setView function not found")
        self.assertIn("_opStartRig", sv.group(1))

    def test_operator_iife_is_es5_compliant(self):
        iife = self._extract_operator_iife()
        # Strip line comments and string literals before checking ES6+ tokens
        stripped = re.sub(r"//[^\n]*", "", iife)
        stripped = re.sub(r'"(?:\\.|[^"\\])*"', '""', stripped)
        stripped = re.sub(r"'(?:\\.|[^'\\])*'", "''", stripped)
        self.assertIsNone(re.search(r"\b(let|const|class)\b", stripped), "Found ES6+ keyword in operator IIFE")
        self.assertNotIn("=>", stripped, "Found arrow function in operator IIFE")
        self.assertNotIn("`", iife, "Found template literal in operator IIFE")


class TestOperatorServerSourceTagging(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_op_test_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(self.assets_dir, exist_ok=True)

        # Minimal valid PNG header bytes for bundled and grok portraits
        png_bytes = b"\x89PNG\r\n\x1a\n"
        for fn in ("operator_hud.png", "operator_rig.png", "grok_1700000001.png"):
            with open(os.path.join(self.assets_dir, fn), "wb") as fh:
                fh.write(png_bytes)

        self.token = "test-operator-token-0123456789abcdef"
        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.DECK_DIR = self.tmpdir
        deck_server.AUTH_TOKEN = self.token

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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _request_json(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = self.base_url
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_op_list_tags_local_and_grok_sources(self):
        status, data = self._request_json("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in data["items"]}
        self.assertEqual(by_portrait["/assets/operator_hud.png"]["source"], "local")
        self.assertEqual(by_portrait["/assets/operator_hud.png"]["video"], "/assets/operator_splash.mp4")
        self.assertEqual(by_portrait["/assets/operator_rig.png"]["source"], "local")
        self.assertEqual(by_portrait["/assets/operator_rig.png"]["video"], "")
        self.assertEqual(by_portrait["/assets/grok_1700000001.png"]["source"], "grok")
        self.assertEqual(by_portrait["/assets/grok_1700000001.png"]["video"], "")

    def test_op_select_derives_source_on_server(self):
        # Client attempts to mark bundled operator_rig.png as grok
        status, data = self._request_json(
            "POST",
            "/api/operator/select",
            {
                "name": "OPERATOR_RIG",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "grok",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["active"]["source"], "local")
        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["source"], "local")

        # Client attempts to mark grok_*.png as local
        status, data = self._request_json(
            "POST",
            "/api/operator/select",
            {
                "name": "GROK_1700000001",
                "portrait": "/assets/grok_1700000001.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["active"]["source"], "grok")
        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["source"], "grok")

    def test_legacy_active_json_source_is_normalized_on_load(self):
        legacy = {
            "id": "default",
            "name": "OPERATOR_RIG",
            "portrait": "/assets/operator_rig.png",
            "video": "",
            "source": "grok",
        }
        with open(os.path.join(self.assets_dir, "active.json"), "w", encoding="utf-8") as fh:
            json.dump(legacy, fh)

        status, data = self._request_json("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(data["active"]["portrait"], "/assets/operator_rig.png")
        self.assertEqual(data["active"]["source"], "local")


if __name__ == "__main__":
    unittest.main()
