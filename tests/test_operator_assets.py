#!/usr/bin/env python3
"""Unit and integration tests for operator roster source metadata, asset validation, and active.json sanitization."""

import base64
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestOperatorAssets(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_op_test_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(self.assets_dir, exist_ok=True)

        # Create realistic local and grok asset fixtures
        for fname in ("operator_hud.png", "operator_rig.png", "grok_1700000001.png"):
            with open(os.path.join(self.assets_dir, fname), "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")
        with open(os.path.join(self.assets_dir, "operator_splash.mp4"), "wb") as fh:
            fh.write(b"\x00\x00\x00\x18ftypmp42")

        self.outside_file = os.path.join(self.tmpdir, "outside.png")
        with open(self.outside_file, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "op-test-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.DECK_DIR = self.tmpdir
        deck_server.DECK_TOKEN_FILE = self.token_file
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
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _auth_headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.base_url,
        }

    def _request(self, method, path, body=None):
        hdrs = self._auth_headers()
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_op_list_emits_explicit_source_for_local_and_grok_assets(self):
        status, payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in payload["items"]}

        self.assertEqual(by_portrait["/assets/operator_hud.png"]["source"], "local")
        self.assertEqual(by_portrait["/assets/operator_hud.png"]["video"], "/assets/operator_splash.mp4")

        self.assertEqual(by_portrait["/assets/operator_rig.png"]["source"], "local")
        self.assertEqual(by_portrait["/assets/operator_rig.png"]["video"], "")

        self.assertEqual(by_portrait["/assets/grok_1700000001.png"]["source"], "grok")
        self.assertEqual(by_portrait["/assets/grok_1700000001.png"]["video"], "")

    def test_select_valid_local_static_and_video_and_grok_operators(self):
        # Select local static portrait
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "OPERATOR_RIG",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active"]["portrait"], "/assets/operator_rig.png")
        self.assertEqual(payload["active"]["video"], "")
        self.assertEqual(payload["active"]["source"], "local")

        # Verify persisted active.json
        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["portrait"], "/assets/operator_rig.png")
        self.assertEqual(saved["source"], "local")

        # Select grok portrait
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "GROK_1700000001",
                "portrait": "/assets/grok_1700000001.png",
                "video": "",
                "source": "grok",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["source"], "grok")

        # Switch back to video operator
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["video"], "/assets/operator_splash.mp4")
        self.assertEqual(payload["active"]["source"], "local")

    def test_select_rejects_invalid_paths_and_leaves_active_json_unchanged(self):
        # Seed a known valid active.json
        valid_req = {
            "name": "OPERATOR_RIG",
            "portrait": "/assets/operator_rig.png",
            "video": "",
            "source": "local",
        }
        status, _ = self._request("POST", "/api/operator/select", valid_req)
        self.assertEqual(status, 200)

        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            before = fh.read()

        # Symlink escaping assets/
        escape_link = os.path.join(self.assets_dir, "escape.png")
        os.symlink(self.outside_file, escape_link)

        bad_payloads = [
            {"portrait": "https://evil.example/x.png", "video": "", "source": "local"},
            {"portrait": "/assets/operator_rig.png", "video": "../../../etc/passwd", "source": "local"},
            {"portrait": "/assets/../outside.png", "video": "", "source": "local"},
            {"portrait": "/assets/operator_rig.png?v=1", "video": "", "source": "local"},
            {"portrait": "/assets/operator_rig.png#frag", "video": "", "source": "local"},
            {"portrait": "/assets/does_not_exist.png", "video": "", "source": "local"},
            {"portrait": "/assets/operator_splash.mp4", "video": "", "source": "local"},
            {"portrait": "/assets/operator_rig.png", "video": "/assets/operator_rig.png", "source": "local"},
            {"portrait": "/assets/escape.png", "video": "", "source": "local"},
            {"portrait": "", "video": "", "source": "local"},
            {"portrait": "/assets/operator_rig.png", "video": "", "source": "external"},
            ["not", "a", "dict"],
        ]

        for bad in bad_payloads:
            status, payload = self._request("POST", "/api/operator/select", bad)
            self.assertEqual(status, 400, f"Expected 400 for payload {bad!r}, got {status}: {payload!r}")
            self.assertFalse(payload["ok"])
            with open(active_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before, f"active.json modified by rejected payload {bad!r}")

    def test_op_active_falls_back_to_default_on_deleted_or_corrupted_active_json(self):
        active_path = os.path.join(self.assets_dir, "active.json")

        cases = [
            # References a deleted portrait file
            json.dumps({
                "id": "deleted",
                "name": "GHOST",
                "portrait": "/assets/deleted_operator.png",
                "video": "",
                "source": "local",
            }),
            # References a deleted video file
            json.dumps({
                "id": "deleted_vid",
                "name": "GHOST",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/deleted_splash.mp4",
                "source": "local",
            }),
            # External URL persisted externally
            json.dumps({
                "id": "evil",
                "name": "EVIL",
                "portrait": "https://evil.example/x.png",
                "video": "../../../etc/passwd",
                "source": "local",
            }),
            # Invalid source
            json.dumps({
                "id": "badsrc",
                "name": "BADSRC",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "untrusted",
            }),
            # Corrupted JSON
            "{not valid json",
        ]

        for raw in cases:
            with open(active_path, "w", encoding="utf-8") as fh:
                fh.write(raw)
            status, payload = self._request("GET", "/api/operator/list")
            self.assertEqual(status, 200)
            act = payload["active"]
            self.assertEqual(act["name"], "RECON01")
            self.assertEqual(act["portrait"], "/assets/operator_hud.webp")
            self.assertEqual(act["video"], "/assets/operator_splash.mp4")
            self.assertEqual(act["source"], "local")

    def test_apply_operator_updates_boot_op_tag_and_is_es5(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Verify the visible bootOpTag element exists in the boot splash markup
        self.assertIn('id="bootOpTag"', html)

        # Extract applyOperator(op) function body up to renderRoster()
        start = html.index("function applyOperator(op){")
        end = html.index("function renderRoster(){", start)
        fn_src = html[start:end]

        # Static checks: null-guarded bootOpTag textContent update & RECON01 fallback
        self.assertIn('var nm=(op.name||"RECON01").toUpperCase();', fn_src)
        self.assertRegex(
            fn_src,
            r'var\s+bt=\$\("bootOpTag"\);if\(bt\)bt\.textContent="OP // "\+nm;',
        )
        self.assertNotIn("bootOpTag.innerHTML", fn_src)

        # Enforce strict ES5 compatibility for Chrome 56 WebView
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, fn_src),
                f"ES5 violation ({label}) found in applyOperator",
            )

        # Dynamic verification in Node.js when available
        node_bin = shutil.which("node")
        if node_bin:
            driver = (
                "var OP_STATE = {active: null, img: null, imgReady: false};\n"
                "var els = {};\n"
                "function $(id) { return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                "function Image() { this.onload = null; this.src = ''; }\n"
                + fn_src
                + "\n"
                "function resetEls(includeTag) {\n"
                "  els = {\n"
                "    bootOpName: {textContent: ''},\n"
                "    bootOpStat: {textContent: ''},\n"
                "    opTitle: {textContent: ''},\n"
                "    opSrc: {textContent: ''},\n"
                "    bootVid: {style: {}, getAttribute: function(){return '';}, setAttribute: function(){}, pause: function(){}, load: function(){}, play: function(){}},\n"
                "    bootOpImg: {style: {}, src: ''}\n"
                "  };\n"
                "  if (includeTag) els.bootOpTag = {textContent: 'OP // RECON01'};\n"
                "}\n"
                "resetEls(true);\n"
                "applyOperator({name: 'ghost_7', portrait: '/assets/operator_rig.png', video: '', source: 'grok'});\n"
                "var res1 = {tag: els.bootOpTag.textContent, name: els.bootOpName.textContent, title: els.opTitle.textContent};\n"
                "resetEls(true);\n"
                "applyOperator({name: '', portrait: '/assets/operator_hud.png', video: '/assets/operator_splash.mp4', source: 'local'});\n"
                "var res2 = {tag: els.bootOpTag.textContent, name: els.bootOpName.textContent};\n"
                "resetEls(false);\n"
                "applyOperator({name: 'vanguard', portrait: '/assets/operator_rig.png', video: '', source: 'local'});\n"
                "var res3 = {name: els.bootOpName.textContent, title: els.opTitle.textContent};\n"
                "console.log(JSON.stringify({res1: res1, res2: res2, res3: res3}));\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", driver],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["res1"]["tag"], "OP // GHOST_7")
            self.assertEqual(out["res1"]["name"], "GHOST_7 · NEURAL RIG")
            self.assertEqual(out["res1"]["title"], "OP · GHOST_7")
            self.assertEqual(out["res2"]["tag"], "OP // RECON01")
            self.assertEqual(out["res2"]["name"], "RECON01 · LIVE FEED")
            self.assertEqual(out["res3"]["name"], "VANGUARD · NEURAL RIG")
            self.assertEqual(out["res3"]["title"], "OP · VANGUARD")

    def test_legacy_query_string_migration_strips_query_and_preserves_operator(self):
        # Replace legacy PNGs with migrated WebP files
        os.unlink(os.path.join(self.assets_dir, "operator_hud.png"))
        os.unlink(os.path.join(self.assets_dir, "operator_rig.png"))
        for fname in ("operator_hud.webp", "operator_rig.webp"):
            with open(os.path.join(self.assets_dir, fname), "wb") as fh:
                fh.write(b"RIFF\x00\x00\x00\x00WEBP")

        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "rig_legacy",
                    "name": "RIG_LEGACY",
                    "portrait": "/assets/operator_rig.png?v=123",
                    "video": "",
                    "source": "local",
                },
                fh,
            )

        status, payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        act = payload["active"]
        self.assertEqual(act["name"], "RIG_LEGACY")
        self.assertEqual(act["portrait"], "/assets/operator_rig.webp")
        self.assertEqual(act["video"], "")
        self.assertEqual(act["source"], "local")

        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "hud_legacy",
                    "name": "HUD_LEGACY",
                    "portrait": "/assets/operator_hud.png?cache=9",
                    "video": "/assets/operator_splash.mp4",
                    "source": "local",
                },
                fh,
            )
        status, payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        act = payload["active"]
        self.assertEqual(act["name"], "HUD_LEGACY")
        self.assertEqual(act["portrait"], "/assets/operator_hud.webp")

        # New writes with query strings must still be rejected
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {"portrait": "/assets/operator_rig.webp?v=1", "video": "", "source": "local"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_partial_select_preserves_grok_source(self):
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "GROK_1700000001",
                "portrait": "/assets/grok_1700000001.png",
                "video": "",
                "source": "grok",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["source"], "grok")

        # Partial update omitting source must preserve "grok"
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {"name": "SCOUT-1"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active"]["name"], "SCOUT-1")
        self.assertEqual(payload["active"]["portrait"], "/assets/grok_1700000001.png")
        self.assertEqual(payload["active"]["source"], "grok")

        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["source"], "grok")
        self.assertEqual(saved["name"], "SCOUT-1")

    def test_op_list_omits_missing_splash_video_and_roster_item_is_selectable(self):
        os.unlink(os.path.join(self.assets_dir, "operator_splash.mp4"))

        status, payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in payload["items"]}
        hud_item = by_portrait["/assets/operator_hud.png"]
        self.assertEqual(hud_item["video"], "")

        # Selecting the roster item returned by _op_list must succeed
        status, sel = self._request("POST", "/api/operator/select", hud_item)
        self.assertEqual(status, 200)
        self.assertTrue(sel["ok"])
        self.assertEqual(sel["active"]["portrait"], "/assets/operator_hud.png")
        self.assertEqual(sel["active"]["video"], "")

    def test_generate_rejects_non_dict_and_malformed_json_with_400(self):
        for bad in (["not", "a", "dict"], "just-a-string", 42):
            status, payload = self._request("POST", "/api/operator/generate", bad)
            self.assertEqual(status, 400, f"Expected 400 for {bad!r}, got {status}")
            self.assertFalse(payload["ok"])

        # Raw malformed JSON
        hdrs = self._auth_headers()
        hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + "/api/operator/generate",
            data=b"{not-valid-json",
            headers=hdrs,
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        err_body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertFalse(err_body["ok"])

    def test_generate_sanitizes_internal_500_error(self):
        secret_msg = "sensitive internal path /root/deck/xai.key leaked"
        with mock.patch.object(deck_server.H, "_op_generate", side_effect=RuntimeError(secret_msg)):
            status, payload = self._request("POST", "/api/operator/generate", {"prompt": "cyber scout"})
        self.assertEqual(status, 500)
        self.assertFalse(payload["ok"])
        self.assertNotIn("sensitive", payload["err"])
        self.assertNotIn("xai.key", payload["err"])
        self.assertEqual(payload["err"], "operator generation failed")

    def _make_fake_url_resp(self, body_bytes, url="https://api.x.ai/v1/images/generations"):
        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()
                return False

            def geturl(self):
                return url

        return _Resp(body_bytes)

    def _patch_external_urlopen(self, handler):
        orig_urlopen = urllib.request.urlopen
        external_calls = []

        def _dispatch(req, *args, **kwargs):
            target = req.full_url if hasattr(req, "full_url") else str(req)
            if target.startswith(self.base_url):
                return orig_urlopen(req, *args, **kwargs)
            external_calls.append(target)
            return handler(target, req, *args, **kwargs)

        return mock.patch("urllib.request.urlopen", side_effect=_dispatch), external_calls

    def test_generate_writes_xai_key_atomically_0600_and_cleans_up_on_failure(self):
        png_bytes = b"\x89PNG\r\n\x1a\nFAKEPNGDATA"
        api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}).encode("utf-8")

        patcher, calls = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with patcher:
            status, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "neon recon", "api_key": "xai-secret-key-123", "save_key": True, "name": "NOVA"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(calls), 1)

        key_file = os.path.join(self.tmpdir, "xai.key")
        self.assertTrue(os.path.isfile(key_file))
        mode = stat.S_IMODE(os.stat(key_file).st_mode)
        self.assertEqual(mode, 0o600)
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "xai-secret-key-123\n")
        leftovers = [f for f in os.listdir(self.tmpdir) if f.startswith(".xai.key.")]
        self.assertEqual(leftovers, [])

        # Verify temp file cleanup if os.replace fails mid-write
        with mock.patch("os.replace", side_effect=OSError("simulated disk error")):
            with self.assertRaises(OSError):
                deck_server._write_op_key(key_file, "xai-another-key")
        leftovers = [f for f in os.listdir(self.tmpdir) if f.startswith(".xai.key.")]
        self.assertEqual(leftovers, [])

    def test_generate_url_validation_rejects_non_https_and_oversize_without_modifying_active(self):
        # Seed active.json
        status, _ = self._request(
            "POST",
            "/api/operator/select",
            {"name": "OPERATOR_RIG", "portrait": "/assets/operator_rig.png", "video": "", "source": "local"},
        )
        self.assertEqual(status, 200)
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            before = fh.read()

        # Non-HTTPS URLs must be rejected before fetching
        for bad_url in ("http://insecure.example/op.png", "file:///etc/passwd", "ftp://example.com/a.png"):
            api_reply = json.dumps({"data": [{"url": bad_url}]}).encode("utf-8")
            patcher, calls = self._patch_external_urlopen(
                lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
            )
            with patcher:
                status, payload = self._request(
                    "POST",
                    "/api/operator/generate",
                    {"prompt": "cyber", "api_key": "xai-test", "save_key": False},
                )
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertEqual(len(calls), 1, f"Should not fetch non-HTTPS URL {bad_url!r}")
            with open(active_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before)

        # Oversize HTTPS response must be rejected without modifying active.json
        https_url = "https://cdn.example/too_big.png"
        api_reply = json.dumps({"data": [{"url": https_url}]}).encode("utf-8")
        oversize_bytes = b"A" * (deck_server.OP_IMAGE_MAX_BYTES + 1)

        def _oversize_handler(target, req, *a, **kw):
            if target == https_url:
                return self._make_fake_url_resp(oversize_bytes, url=https_url)
            return self._make_fake_url_resp(api_reply)

        patcher, calls = self._patch_external_urlopen(_oversize_handler)
        with patcher:
            status, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyber", "api_key": "xai-test", "save_key": False},
            )
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("size", payload["err"].lower())
        self.assertEqual(len(calls), 2)
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)

    def test_generate_writes_unique_atomic_pngs_in_same_second_and_cleans_up_on_failure(self):
        png_bytes = b"\x89PNG\r\n\x1a\nUNIQUE_IMAGE_BYTES"
        api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}).encode("utf-8")

        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with mock.patch("time.time", return_value=1700001234.0), patcher:
            st1, p1 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "operator one", "api_key": "xai-test", "save_key": False, "name": "OP1"},
            )
            st2, p2 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "operator two", "api_key": "xai-test", "save_key": False, "name": "OP2"},
            )

        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertTrue(p1["ok"])
        self.assertTrue(p2["ok"])
        self.assertNotEqual(p1["active"]["id"], p2["active"]["id"])
        self.assertNotEqual(p1["active"]["portrait"], p2["active"]["portrait"])
        self.assertRegex(p1["active"]["portrait"], r"^/assets/grok_1700001234_[0-9a-f]{8}\.png$")
        self.assertRegex(p2["active"]["portrait"], r"^/assets/grok_1700001234_[0-9a-f]{8}\.png$")

        for res in (p1, p2):
            fn = os.path.basename(res["active"]["portrait"])
            with open(os.path.join(self.assets_dir, fn), "rb") as fh:
                self.assertEqual(fh.read(), png_bytes)

        tmp_files = [f for f in os.listdir(self.assets_dir) if f.endswith(".tmp")]
        self.assertEqual(tmp_files, [])

        # Verify temp file cleanup if os.replace fails mid-write
        with mock.patch("os.replace", side_effect=OSError("simulated disk error")):
            with self.assertRaises(OSError):
                deck_server._write_op_image(self.assets_dir, "grok_fail.png", png_bytes)
        tmp_files = [f for f in os.listdir(self.assets_dir) if f.endswith(".tmp")]
        self.assertEqual(tmp_files, [])


if __name__ == "__main__":
    unittest.main()
