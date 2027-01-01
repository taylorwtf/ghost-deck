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

    def _make_fake_url_resp(self, body_bytes, url="https://api.x.ai/v1/images/generations", status=200):
        class _Resp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()
                return False

            def geturl(self):
                return url

        return _Resp(body_bytes)

    def _patch_external_urlopen(self, handler):
        external_calls = []

        def _dispatch(req, *args, **kwargs):
            target = req.full_url if hasattr(req, "full_url") else str(req)
            external_calls.append(target)
            return handler(target, req, *args, **kwargs)

        return mock.patch.object(deck_server._OP_GEN_OPENER, "open", side_effect=_dispatch), external_calls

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
        public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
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

    def test_op_active_normalizes_legacy_query_strings_without_resetting_to_recon01(self):
        # Replace operator_hud.png with operator_hud.webp to match legacy migration
        os.unlink(os.path.join(self.assets_dir, "operator_hud.png"))
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")

        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "legacy",
                    "name": "VALKYRIE",
                    "portrait": "/assets/operator_hud.png?v=rig2",
                    "video": "/assets/operator_splash.mp4?v=mindelta1",
                    "source": "local",
                },
                fh,
            )

        status, payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        act = payload["active"]
        self.assertEqual(act["name"], "VALKYRIE")
        self.assertEqual(act["portrait"], "/assets/operator_hud.webp")
        self.assertEqual(act["video"], "/assets/operator_splash.mp4")

        # Active custom codename should also appear in the roster list
        by_portrait = {item["portrait"]: item for item in payload["items"]}
        self.assertEqual(by_portrait["/assets/operator_hud.webp"]["name"], "VALKYRIE")

    def test_roster_sidecar_persists_custom_codenames_across_select_and_list(self):
        # Select operator_rig.png with custom codename VALKYRIE
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "VALKYRIE",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active"]["name"], "VALKYRIE")

        # roster.json sidecar should persist the custom metadata
        roster_path = os.path.join(self.assets_dir, "roster.json")
        self.assertTrue(os.path.isfile(roster_path))
        with open(roster_path, "r", encoding="utf-8") as fh:
            roster_data = json.load(fh)
        self.assertEqual(roster_data["/assets/operator_rig.png"]["name"], "VALKYRIE")

        # Switch away to another operator
        status, _ = self._request(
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

        # Listing should still preserve VALKYRIE for operator_rig.png
        status, list_payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in list_payload["items"]}
        self.assertEqual(by_portrait["/assets/operator_rig.png"]["name"], "VALKYRIE")
        self.assertEqual(by_portrait["/assets/operator_hud.png"]["name"], "RECON01")

    def test_op_generate_same_second_unique_filenames_and_roster_metadata(self):
        import base64
        from unittest import mock

        img_a = b"\x89PNG\r\n\x1a\nIMAGE_A_BYTES"
        img_b = b"\x89PNG\r\n\x1a\nIMAGE_B_BYTES"
        responses = [img_a, img_b]
        call_idx = {"n": 0}

        class _FakeResp:
            def __init__(self, raw_bytes):
                self._body = json.dumps(
                    {"data": [{"b64_json": base64.b64encode(raw_bytes).decode("ascii")}]}
                ).encode("utf-8")
                self.status = 200

            def read(self, amt=-1):
                return self._body if amt is None or amt < 0 else self._body[:amt]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_open(req, timeout=60):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                raw = responses[call_idx["n"]]
                call_idx["n"] += 1
                return _FakeResp(raw)
            raise AssertionError(f"Unexpected upstream open: {url}")

        with mock.patch.object(deck_server._OP_GEN_OPENER, "open", side_effect=_fake_open), mock.patch(
            "deck_server.time.time", return_value=1700000123.45
        ):
            s1, p1 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyberpunk recon", "name": "VALKYRIE", "api_key": "test-key", "save_key": False},
            )
            s2, p2 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "orbital sigint", "name": "SPECTRE", "api_key": "test-key", "save_key": False},
            )

        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertTrue(p1["ok"])
        self.assertTrue(p2["ok"])

        port1 = p1["active"]["portrait"]
        port2 = p2["active"]["portrait"]
        self.assertRegex(port1, r"^/assets/grok_1700000123_[0-9a-f]{8}\.png$")
        self.assertRegex(port2, r"^/assets/grok_1700000123_[0-9a-f]{8}\.png$")
        self.assertNotEqual(port1, port2)

        # Verify bytes on disk were not overwritten
        with open(os.path.join(self.assets_dir, os.path.basename(port1)), "rb") as fh:
            self.assertEqual(fh.read(), img_a)
        with open(os.path.join(self.assets_dir, os.path.basename(port2)), "rb") as fh:
            self.assertEqual(fh.read(), img_b)

        # Verify both custom codenames appear in /api/operator/list
        s_list, list_payload = self._request("GET", "/api/operator/list")
        self.assertEqual(s_list, 200)
        by_portrait = {item["portrait"]: item for item in list_payload["items"]}
        self.assertEqual(by_portrait[port1]["name"], "VALKYRIE")
        self.assertEqual(by_portrait[port1]["prompt"], "cyberpunk recon")
        self.assertEqual(by_portrait[port2]["name"], "SPECTRE")
        self.assertEqual(by_portrait[port2]["prompt"], "orbital sigint")

    def test_op_generate_concurrent_request_returns_409(self):
        import base64
        from unittest import mock

        started = threading.Event()
        release = threading.Event()
        xai_calls = {"n": 0}

        class _SlowResp:
            status = 200

            def read(self, amt=-1):
                body = json.dumps(
                    {"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\nOK").decode("ascii")}]}
                ).encode("utf-8")
                return body if amt is None or amt < 0 else body[:amt]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_open(req, timeout=60):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                xai_calls["n"] += 1
                started.set()
                release.wait(timeout=5)
                return _SlowResp()
            raise AssertionError(f"Unexpected upstream open: {url}")

        first_result = {}

        def _run_first():
            first_result["res"] = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "first prompt", "name": "ALPHA", "api_key": "test-key", "save_key": False},
            )

        with mock.patch.object(deck_server._OP_GEN_OPENER, "open", side_effect=_fake_open):
            t1 = threading.Thread(target=_run_first)
            t1.start()
            self.assertTrue(started.wait(timeout=5), "First generate request did not reach xAI")

            s2, p2 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "second prompt", "name": "BETA", "api_key": "test-key", "save_key": False},
            )
            release.set()
            t1.join(timeout=5)

        self.assertEqual(s2, 409)
        self.assertEqual(p2, {"ok": False, "err": "generation already in progress"})
        self.assertEqual(xai_calls["n"], 1)
        s1, p1 = first_result["res"]
        self.assertEqual(s1, 200)
        self.assertTrue(p1["ok"])
        self.assertEqual(p1["active"]["name"], "ALPHA")

    def test_generate_blocks_3xx_redirects_for_xai_and_image_download(self):
        # Verify the module opener actually installs _NoRedirectHandler and does not follow HTTP 302
        self.assertTrue(
            any(isinstance(h, deck_server._NoRedirectHandler) for h in deck_server._OP_GEN_OPENER.handlers)
        )

        # Seed existing key and active.json to ensure failed redirects mutate neither
        key_file = os.path.join(self.tmpdir, "xai.key")
        deck_server._write_op_key(key_file, "xai-good-key")
        status, _ = self._request(
            "POST",
            "/api/operator/select",
            {"name": "OPERATOR_RIG", "portrait": "/assets/operator_rig.png", "video": "", "source": "local"},
        )
        self.assertEqual(status, 200)
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            active_before = fh.read()

        # 1) xAI endpoint raises 302 HTTPError
        def _xai_302_err(target, req, *a, **kw):
            raise urllib.error.HTTPError(target, 302, "Found", {"Location": "https://evil.example/steal"}, io.BytesIO(b""))

        patcher, calls = self._patch_external_urlopen(_xai_302_err)
        with patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-new-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("redirect", payload["err"].lower())
        self.assertEqual(len(calls), 1)

        # 2) xAI endpoint returns a 307 response status directly
        patcher, calls = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(b"", status=307)
        )
        with patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-new-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("redirect", payload["err"].lower())
        self.assertEqual(len(calls), 1)

        # 3) Image download URL raises 302 HTTPError
        img_url = "https://cdn.example/redirect.png"
        api_reply = json.dumps({"data": [{"url": img_url}]}).encode("utf-8")

        def _img_302_err(target, req, *a, **kw):
            if target == img_url:
                raise urllib.error.HTTPError(target, 302, "Found", {"Location": "http://127.0.0.1/secret"}, io.BytesIO(b""))
            return self._make_fake_url_resp(api_reply)

        patcher, calls = self._patch_external_urlopen(_img_302_err)
        public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-new-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("redirect", payload["err"].lower())
        self.assertEqual(len(calls), 2)

        # 4) Image download URL returns 301 response status directly
        def _img_301_resp(target, req, *a, **kw):
            if target == img_url:
                return self._make_fake_url_resp(b"", url=img_url, status=301)
            return self._make_fake_url_resp(api_reply)

        patcher, calls = self._patch_external_urlopen(_img_301_resp)
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-new-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("redirect", payload["err"].lower())
        self.assertEqual(len(calls), 2)

        # Key and active.json must remain unchanged
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "xai-good-key\n")
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), active_before)

    def test_generate_rejects_oversized_xai_response_and_caps_error_reads(self):
        # OP_API_MAX_BYTES must accommodate base64-encoded images up to OP_IMAGE_MAX_BYTES
        self.assertGreater(deck_server.OP_API_MAX_BYTES, deck_server.OP_IMAGE_MAX_BYTES * 4 // 3)

        key_file = os.path.join(self.tmpdir, "xai.key")
        deck_server._write_op_key(key_file, "xai-existing-key")

        # Oversized xAI JSON body must be rejected via _read_bounded
        small_cap = 256
        oversize_json = b"{" + (b"x" * (small_cap + 10)) + b"}"
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(oversize_json)
        )
        with mock.patch.object(deck_server, "OP_API_MAX_BYTES", small_cap), patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-bad-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("size", payload["err"].lower())

        # HTTPError body read must be capped to OP_API_MAX_ERROR_BYTES
        read_sizes = []

        class _TrackingErrorStream(io.BytesIO):
            def read(self, amt=-1):
                read_sizes.append(amt)
                return super().read(amt)

        def _xai_500(target, req, *a, **kw):
            fp = _TrackingErrorStream(b"E" * (deck_server.OP_API_MAX_ERROR_BYTES + 500))
            raise urllib.error.HTTPError(target, 500, "Internal Server Error", {}, fp)

        patcher, _ = self._patch_external_urlopen(_xai_500)
        with patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-bad-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("xAI HTTP 500", payload["err"])
        self.assertEqual(read_sizes, [deck_server.OP_API_MAX_ERROR_BYTES])

        # Existing key must not have been overwritten
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "xai-existing-key\n")

    def test_generate_validates_image_magic_bytes_and_saves_jpeg_and_webp_extensions(self):
        # Seed active.json and key
        key_file = os.path.join(self.tmpdir, "xai.key")
        deck_server._write_op_key(key_file, "xai-working-key")
        status, _ = self._request(
            "POST",
            "/api/operator/select",
            {"name": "OPERATOR_RIG", "portrait": "/assets/operator_rig.png", "video": "", "source": "local"},
        )
        self.assertEqual(status, 200)
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            active_before = fh.read()
        files_before = set(os.listdir(self.assets_dir))

        # Non-image payloads via b64_json and url must be rejected before writing files or key
        for bad_payload in (b"<html><body>not an image</body></html>", b"GIF89aFAKEGIF", b"RIFF\x00\x00\x00\x00WAVE"):
            api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(bad_payload).decode("ascii")}]}).encode("utf-8")
            patcher, _ = self._patch_external_urlopen(
                lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
            )
            with patcher:
                st, payload = self._request(
                    "POST",
                    "/api/operator/generate",
                    {"prompt": "recon", "api_key": "xai-untrusted-key", "save_key": True},
                )
            self.assertEqual(st, 200)
            self.assertFalse(payload["ok"])
            self.assertIn("image", payload["err"].lower())

        img_url = "https://cdn.example/not_an_image.png"
        api_reply = json.dumps({"data": [{"url": img_url}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: (
                self._make_fake_url_resp(b"<svg></svg>", url=img_url)
                if target == img_url
                else self._make_fake_url_resp(api_reply)
            )
        )
        public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-untrusted-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(set(os.listdir(self.assets_dir)), files_before)
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), active_before)
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "xai-working-key\n")

        # Valid JPEG payload must save with .jpg extension
        jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00FAKEJPEGDATA"
        jpeg_reply = json.dumps({"data": [{"b64_json": base64.b64encode(jpeg_bytes).decode("ascii")}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(jpeg_reply)
        )
        with patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "jpeg recon", "name": "KESTREL", "api_key": "xai-working-key", "save_key": False},
            )
        self.assertEqual(st, 200)
        self.assertTrue(payload["ok"])
        self.assertRegex(payload["active"]["portrait"], r"^/assets/grok_\d+_[0-9a-f]{8}\.jpg$")
        with open(os.path.join(self.assets_dir, os.path.basename(payload["active"]["portrait"])), "rb") as fh:
            self.assertEqual(fh.read(), jpeg_bytes)

        # Valid WebP payload via HTTPS URL must save with .webp extension
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 FAKEWEBPDATA"
        webp_url = "https://cdn.example/operator.webp"
        webp_reply = json.dumps({"data": [{"url": webp_url}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: (
                self._make_fake_url_resp(webp_bytes, url=webp_url)
                if target == webp_url
                else self._make_fake_url_resp(webp_reply)
            )
        )
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "webp recon", "name": "VIPER", "api_key": "xai-working-key", "save_key": False},
            )
        self.assertEqual(st, 200)
        self.assertTrue(payload["ok"])
        self.assertRegex(payload["active"]["portrait"], r"^/assets/grok_\d+_[0-9a-f]{8}\.webp$")
        with open(os.path.join(self.assets_dir, os.path.basename(payload["active"]["portrait"])), "rb") as fh:
            self.assertEqual(fh.read(), webp_bytes)

    def test_generate_preserves_existing_key_on_failure_and_tolerates_key_write_error_after_success(self):
        key_file = os.path.join(self.tmpdir, "xai.key")
        deck_server._write_op_key(key_file, "xai-good-key")

        # 1) Failed xAI auth (401) must NOT overwrite existing xai.key
        def _xai_401(target, req, *a, **kw):
            raise urllib.error.HTTPError(target, 401, "Unauthorized", {}, io.BytesIO(b"invalid api key"))

        patcher, _ = self._patch_external_urlopen(_xai_401)
        with patcher:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyber scout", "api_key": "xai-typo-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("401", payload["err"])
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "xai-good-key\n")

        # 2) Valid generation still succeeds and saves portrait even if _write_op_key fails
        png_bytes = b"\x89PNG\r\n\x1a\nKEYWRITEFAILOK"
        api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with patcher, mock.patch.object(deck_server, "_write_op_key", side_effect=OSError("read-only fs")):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyber scout", "name": "PHANTOM", "api_key": "xai-new-good-key", "save_key": True},
            )
        self.assertEqual(st, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active"]["name"], "PHANTOM")
        with open(os.path.join(self.assets_dir, os.path.basename(payload["active"]["portrait"])), "rb") as fh:
            self.assertEqual(fh.read(), png_bytes)

    def test_operator_studio_client_guards_and_es5(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Requirement 7: #opGoBtn is a <button type="button">
        self.assertIn('<button type="button" class="btn op-go" id="opGoBtn">GENERATE WITH GROK</button>', html)

        # Extract entire Operator Studio IIFE
        marker = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="
        start = html.index(marker)
        end = html.index("</script>", start)
        iife_src = html[start:end]

        # Enforce strict ES5 across the entire Operator Studio IIFE
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, iife_src),
                f"ES5 violation ({label}) found in Operator Studio IIFE",
            )

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for client guard verification")

        driver = (
            "var window = {};\n"
            "var VIEW = 'hud';\n"
            "var HUD_CONS = [], HUD_HOVER = null, DRAWK = null, DW = null;\n"
            "var toasts = [], sfxLog = [], fieldErrors = [], images = [], drawTexts = [], drawImages = [];\n"
            "var fetchLog = [], pendingGenResolve = null, fetchMode = 'init';\n"
            "function toast(m){ toasts.push(String(m)); }\n"
            "function sfx(k){ sfxLog.push(String(k)); }\n"
            "function esc(s){ return String(s||''); }\n"
            "function setFieldError(el,errEl,msg){ fieldErrors.push(msg); if(errEl) errEl.textContent=msg; }\n"
            "function clearFieldError(el,errEl){ if(errEl) errEl.textContent=''; }\n"
            "var rafCb = null;\n"
            "function requestAnimationFrame(cb){ rafCb = cb; }\n"
            "function Image(){ this.onload=null; this.onerror=null; this.src=''; this.naturalWidth=100; this.naturalHeight=100; images.push(this); }\n"
            "var fakeCtx = {\n"
            "  clearRect:function(){}, strokeStyle:'', lineWidth:1, beginPath:function(){}, moveTo:function(){}, lineTo:function(){}, stroke:function(){},\n"
            "  fillStyle:'', font:'', textAlign:'left', save:function(){}, restore:function(){}, fillRect:function(){},\n"
            "  drawImage:function(im){ drawImages.push(im); },\n"
            "  fillText:function(txt){ drawTexts.push(txt); }\n"
            "};\n"
            "var els = {\n"
            "  opRoster: {innerHTML:'', querySelectorAll:function(){return [];}},\n"
            "  opGenStat: {textContent:''},\n"
            "  opPrompt: {value:'cyberpunk recon', addEventListener:function(){}},\n"
            "  opName: {value:'VALKYRIE'},\n"
            "  opKey: {value:''},\n"
            "  opPromptErr: {textContent:''},\n"
            "  opGoBtn: {textContent:'GENERATE WITH GROK', disabled:false, onclick:null},\n"
            "  opBtn: {onclick:null}, opDrawer: {style:{display:'none'}}, opCycleBtn: {onclick:null},\n"
            "  opCanvas: {width:276, height:316, getContext:function(){return fakeCtx;}},\n"
            "  bootOpName: {textContent:''}, bootOpTag: {textContent:''}, bootOpStat: {textContent:''},\n"
            "  opTitle: {textContent:''}, opSrc: {textContent:''},\n"
            "  bootVid: {style:{}, getAttribute:function(){return '';}, setAttribute:function(){}, pause:function(){}, load:function(){}, play:function(){}},\n"
            "  bootOpImg: {style:{}, src:''}\n"
            "};\n"
            "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
            "var document = { querySelectorAll: function(){ return []; } };\n"
            "function fetch(url, opts){\n"
            "  fetchLog.push({url:url, opts:opts||null});\n"
            "  if(url === '/api/operator/list'){\n"
            "    if(fetchMode === 'init'){\n"
            "      return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({\n"
            "        active:{name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'},\n"
            "        items:[\n"
            "          {name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'},\n"
            "          {name:'VALKYRIE', portrait:'/assets/operator_rig.png', video:'', source:'local'}\n"
            "        ],\n"
            "        grok_ready:true\n"
            "      }); }});\n"
            "    }\n"
            "    if(fetchMode === 'list_401'){\n"
            "      return Promise.resolve({ok:false, status:401, json:function(){ return Promise.resolve({ok:false, err:'unauthorized'}); }});\n"
            "    }\n"
            "    if(fetchMode === 'list_500'){\n"
            "      return Promise.resolve({ok:false, status:500, json:function(){ return Promise.resolve({ok:false, err:'boom'}); }});\n"
            "    }\n"
            "    if(fetchMode === 'post_gen'){\n"
            "      return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({\n"
            "        active:{name:'VALKYRIE', portrait:'/assets/grok_1_abcd1234.png?v=1', video:'', source:'grok'},\n"
            "        items:[\n"
            "          {name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'},\n"
            "          {name:'VALKYRIE', portrait:'/assets/grok_1_abcd1234.png?v=1', video:'', source:'grok'}\n"
            "        ],\n"
            "        grok_ready:true\n"
            "      }); }});\n"
            "    }\n"
            "  }\n"
            "  if(url === '/api/operator/generate'){\n"
            "    return new Promise(function(resolve){ pendingGenResolve = resolve; });\n"
            "  }\n"
            "  if(url === '/api/operator/select'){\n"
            "    if(fetchMode === 'select_500'){\n"
            "      return Promise.resolve({ok:false, status:500, json:function(){ return Promise.resolve({ok:false, err:'disk full'}); }});\n"
            "    }\n"
            "    return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({ok:true, active:JSON.parse(opts.body)}); }});\n"
            "  }\n"
            "  return Promise.reject(new Error('unexpected '+url));\n"
            "}\n"
            + iife_src
            + "\n"
            "function flush(){ return new Promise(function(r){ setTimeout(r, 25); }); }\n"
            "var out = {};\n"
            "flush().then(function(){\n"
            "  // Initial image loads successfully\n"
            "  images[0].onload();\n"
            "  out.rosterInit = els.opRoster.innerHTML;\n"
            "  // Test 401 preserves roster\n"
            "  fetchMode = 'list_401';\n"
            "  els.opBtn.onclick();\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.rosterAfter401 = els.opRoster.innerHTML;\n"
            "  out.statAfter401 = els.opGenStat.textContent;\n"
            "  out.toastAfter401 = toasts[toasts.length - 1];\n"
            "  // Test 500 preserves roster\n"
            "  fetchMode = 'list_500';\n"
            "  els.opBtn.onclick();\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.rosterAfter500 = els.opRoster.innerHTML;\n"
            "  out.statAfter500 = els.opGenStat.textContent;\n"
            "  // Test double-click on #opGoBtn dispatches only 1 POST\n"
            "  fetchMode = 'post_gen';\n"
            "  els.opGoBtn.onclick();\n"
            "  out.disabledWhileGen = els.opGoBtn.disabled;\n"
            "  els.opGoBtn.onclick();\n"
            "  out.genPostCount = fetchLog.filter(function(f){ return f.url === '/api/operator/generate'; }).length;\n"
            "  pendingGenResolve({ok:true, status:200, json:function(){ return Promise.resolve({ok:true, active:{name:'VALKYRIE', portrait:'/assets/grok_1_abcd1234.png?v=1', video:'', source:'grok'}}); }});\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.disabledAfterGen = els.opGoBtn.disabled;\n"
            "  out.statAfterGen = els.opGenStat.textContent;\n"
            "  // Check last Image src has no double '?'\n"
            "  var lastImg = images[images.length - 1];\n"
            "  out.lastImgSrc = lastImg.src;\n"
            "  // Trigger onerror on lastImg, then run drawOpRig()\n"
            "  drawTexts = []; drawImages = [];\n"
            "  lastImg.onerror();\n"
            "  rafCb();\n"
            "  out.drawTextsOnErr = drawTexts.slice();\n"
            "  out.drawImagesOnErr = drawImages.length;\n"
            "  // Stale image onload should be ignored\n"
            "  var staleImg = images[0];\n"
            "  staleImg.onload();\n"
            "  drawTexts = []; drawImages = [];\n"
            "  rafCb();\n"
            "  out.drawImagesAfterStale = drawImages.length;\n"
            "  // Failing selectOperator shows error toast and alert sfx\n"
            "  fetchMode = 'select_500';\n"
            "  toasts = []; sfxLog = [];\n"
            "  els.opCycleBtn.onclick();\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.selectErrToast = toasts[toasts.length - 1];\n"
            "  out.selectErrSfx = sfxLog[sfxLog.length - 1];\n"
            "  var selCall = fetchLog.filter(function(f){ return f.url === '/api/operator/select'; })[0];\n"
            "  out.cycleSentName = JSON.parse(selCall.opts.body).name;\n"
            "  console.log(JSON.stringify(out));\n"
            "});\n"
        )

        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout.strip())
        self.assertIn("VALKYRIE", out["rosterInit"])
        self.assertEqual(out["rosterAfter401"], out["rosterInit"])
        self.assertIn("401", out["statAfter401"])
        self.assertIn("401", out["toastAfter401"])
        self.assertEqual(out["rosterAfter500"], out["rosterInit"])
        self.assertIn("500", out["statAfter500"])
        self.assertTrue(out["disabledWhileGen"])
        self.assertFalse(out["disabledAfterGen"])
        self.assertEqual(out["genPostCount"], 1)
        self.assertEqual(out["statAfterGen"], "SYNTH LOCKED · VALKYRIE")
        self.assertEqual(out["lastImgSrc"].count("?"), 1)
        self.assertIn("?v=1&t=", out["lastImgSrc"])
        self.assertIn("PORTRAIT UNAVAILABLE", out["drawTextsOnErr"])
        self.assertEqual(out["drawImagesOnErr"], 0)
        self.assertEqual(out["drawImagesAfterStale"], 0)
        self.assertEqual(out["selectErrToast"], "disk full")
        self.assertEqual(out["selectErrSfx"], "alert")
        self.assertEqual(out["cycleSentName"], "RECON01")

    def test_operator_list_failure_marks_portrait_unavailable_and_recovers(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        marker = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="
        start = html.index(marker)
        end = html.index("</script>", start)
        iife_src = html[start:end]

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for client guard verification")

        def run_scenario(initial_mode):
            driver = (
                "var window = {};\n"
                "var VIEW = 'hud';\n"
                "var HUD_CONS = [], HUD_HOVER = null, DRAWK = null, DW = null;\n"
                "var toasts = [], sfxLog = [], images = [], drawTexts = [], drawImages = [];\n"
                "var fetchMode = " + json.dumps(initial_mode) + ";\n"
                "function toast(m){ toasts.push(String(m)); }\n"
                "function sfx(k){ sfxLog.push(String(k)); }\n"
                "function esc(s){ return String(s||''); }\n"
                "function setFieldError(el,errEl,msg){ if(errEl) errEl.textContent=msg; }\n"
                "function clearFieldError(el,errEl){ if(errEl) errEl.textContent=''; }\n"
                "var rafCb = null;\n"
                "function requestAnimationFrame(cb){ rafCb = cb; }\n"
                "function Image(){ this.onload=null; this.onerror=null; this.src=''; this.naturalWidth=100; this.naturalHeight=100; images.push(this); }\n"
                "var fakeCtx = {\n"
                "  clearRect:function(){}, strokeStyle:'', lineWidth:1, beginPath:function(){}, moveTo:function(){}, lineTo:function(){}, stroke:function(){},\n"
                "  fillStyle:'', font:'', textAlign:'left', save:function(){}, restore:function(){}, fillRect:function(){},\n"
                "  drawImage:function(im){ drawImages.push(im); },\n"
                "  fillText:function(txt){ drawTexts.push(txt); }\n"
                "};\n"
                "var els = {\n"
                "  opRoster: {innerHTML:'', querySelectorAll:function(){return [];}},\n"
                "  opGenStat: {textContent:''},\n"
                "  opPrompt: {value:'cyberpunk recon', addEventListener:function(){}},\n"
                "  opName: {value:'VALKYRIE'},\n"
                "  opKey: {value:''},\n"
                "  opPromptErr: {textContent:''},\n"
                "  opGoBtn: {textContent:'GENERATE WITH GROK', disabled:false, onclick:null},\n"
                "  opBtn: {onclick:null}, opDrawer: {style:{display:'none'}}, opCycleBtn: {onclick:null},\n"
                "  opCanvas: {width:276, height:316, getContext:function(){return fakeCtx;}},\n"
                "  bootOpName: {textContent:''}, bootOpTag: {textContent:''}, bootOpStat: {textContent:''},\n"
                "  opTitle: {textContent:''}, opSrc: {textContent:''},\n"
                "  bootVid: {style:{}, getAttribute:function(){return '';}, setAttribute:function(){}, pause:function(){}, load:function(){}, play:function(){}},\n"
                "  bootOpImg: {style:{}, src:''}\n"
                "};\n"
                "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                "var document = { querySelectorAll: function(){ return []; } };\n"
                "function fetch(url, opts){\n"
                "  if(url === '/api/operator/list'){\n"
                "    if(fetchMode === 'startup_500'){\n"
                "      return Promise.resolve({ok:false, status:500, json:function(){ return Promise.resolve({ok:false, err:'boom'}); }});\n"
                "    }\n"
                "    if(fetchMode === 'missing_active'){\n"
                "      return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({\n"
                "        items:[{name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'}],\n"
                "        grok_ready:false\n"
                "      }); }});\n"
                "    }\n"
                "    if(fetchMode === 'malformed'){\n"
                "      return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({bad:true}); }});\n"
                "    }\n"
                "    if(fetchMode === 'ok'){\n"
                "      return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({\n"
                "        active:{name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'},\n"
                "        items:[{name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'}],\n"
                "        grok_ready:true\n"
                "      }); }});\n"
                "    }\n"
                "  }\n"
                "  if(url === '/api/operator/generate'){\n"
                "    return Promise.resolve({ok:true, status:200, json:function(){ return Promise.resolve({\n"
                "      ok:true,\n"
                "      active:{name:'VALKYRIE', portrait:'/assets/grok_1_abcd1234.png', video:'', source:'grok'}\n"
                "    }); }});\n"
                "  }\n"
                "  return Promise.reject(new Error('unexpected '+url));\n"
                "}\n"
                + iife_src
                + "\n"
                "function flush(){ return new Promise(function(r){ setTimeout(r, 25); }); }\n"
                "var out = {};\n"
                "flush().then(function(){\n"
                "  drawTexts = []; drawImages = [];\n"
                "  rafCb();\n"
                "  out.startupTexts = drawTexts.slice();\n"
                "  out.startupImages = drawImages.length;\n"
                "  // Retry succeeds when operator drawer opens\n"
                "  fetchMode = 'ok';\n"
                "  els.opBtn.onclick();\n"
                "  return flush();\n"
                "}).then(function(){\n"
                "  out.imagesAfterRetry = images.length;\n"
                "  images[images.length - 1].onload();\n"
                "  drawTexts = []; drawImages = [];\n"
                "  rafCb();\n"
                "  out.retryTexts = drawTexts.slice();\n"
                "  out.retryImages = drawImages.length;\n"
                "  // Subsequent 500 refresh keeps the loaded portrait\n"
                "  fetchMode = 'startup_500';\n"
                "  els.opBtn.onclick();\n"
                "  return flush();\n"
                "}).then(function(){\n"
                "  drawTexts = []; drawImages = [];\n"
                "  rafCb();\n"
                "  out.refresh500Texts = drawTexts.slice();\n"
                "  out.refresh500Images = drawImages.length;\n"
                "  // opGoBtn calls applyOperator(d.active) then loadOperators(true); a 500 refresh before onload must not mark imgError\n"
                "  fetchMode = 'startup_500';\n"
                "  els.opGoBtn.onclick();\n"
                "  return flush();\n"
                "}).then(function(){\n"
                "  drawTexts = []; drawImages = [];\n"
                "  rafCb();\n"
                "  out.postGenRefresh500Texts = drawTexts.slice();\n"
                "  images[images.length - 1].onload();\n"
                "  drawTexts = []; drawImages = [];\n"
                "  rafCb();\n"
                "  out.postGenLoadedImages = drawImages.length;\n"
                "  console.log(JSON.stringify(out));\n"
                "});\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", driver],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return json.loads(proc.stdout.strip())

        for mode in ("startup_500", "missing_active", "malformed"):
            with self.subTest(mode=mode):
                out = run_scenario(mode)
                self.assertIn("PORTRAIT UNAVAILABLE", out["startupTexts"])
                self.assertNotIn("LOADING OPERATOR...", out["startupTexts"])
                self.assertEqual(out["startupImages"], 0)
                self.assertGreaterEqual(out["imagesAfterRetry"], 1)
                self.assertEqual(out["retryImages"], 1)
                self.assertEqual(out["retryTexts"], [])
                self.assertEqual(out["refresh500Images"], 1)
                self.assertEqual(out["refresh500Texts"], [])
                self.assertNotIn("PORTRAIT UNAVAILABLE", out["postGenRefresh500Texts"])
                self.assertEqual(out["postGenLoadedImages"], 1)

    def test_recon01_preserved_across_round_trip_select_switch(self):
        # Test with canonical operator_hud.webp on disk
        os.unlink(os.path.join(self.assets_dir, "operator_hud.png"))
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")

        status, list_init = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(list_init["active"]["name"], "RECON01")
        by_portrait = {item["portrait"]: item for item in list_init["items"]}
        self.assertEqual(by_portrait["/assets/operator_hud.webp"]["name"], "RECON01")

        # Switch away to OPERATOR_RIG using the exact item from /api/operator/list
        rig_item = by_portrait["/assets/operator_rig.png"]
        status, sel_rig = self._request("POST", "/api/operator/select", rig_item)
        self.assertEqual(status, 200)
        self.assertTrue(sel_rig["ok"])
        self.assertEqual(sel_rig["active"]["portrait"], "/assets/operator_rig.png")

        # Listing after switch away must still report RECON01 for operator_hud.webp
        status, list_after = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait_after = {item["portrait"]: item for item in list_after["items"]}
        hud_item = by_portrait_after["/assets/operator_hud.webp"]
        self.assertEqual(hud_item["name"], "RECON01")

        # Switch back using the exact item returned by /api/operator/list
        status, sel_back = self._request("POST", "/api/operator/select", hud_item)
        self.assertEqual(status, 200)
        self.assertTrue(sel_back["ok"])
        self.assertEqual(sel_back["active"]["name"], "RECON01")
        self.assertEqual(sel_back["active"]["portrait"], "/assets/operator_hud.webp")

        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            saved_active = json.load(fh)
        self.assertEqual(saved_active["name"], "RECON01")

        with open(os.path.join(self.assets_dir, "roster.json"), "r", encoding="utf-8") as fh:
            saved_roster = json.load(fh)
        self.assertEqual(saved_roster["/assets/operator_hud.webp"]["name"], "RECON01")

    def test_recon01_preserved_across_grok_generate_and_switch_back(self):
        os.unlink(os.path.join(self.assets_dir, "operator_hud.png"))
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")

        png_bytes = b"\x89PNG\r\n\x1a\nFAKE_GROK_PNG"
        api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with patcher:
            status, gen_res = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyberpunk recon", "name": "NOVA", "api_key": "xai-test", "save_key": False},
            )
        self.assertEqual(status, 200)
        self.assertTrue(gen_res["ok"])
        self.assertEqual(gen_res["active"]["name"], "NOVA")

        with open(os.path.join(self.assets_dir, "roster.json"), "r", encoding="utf-8") as fh:
            roster_data = json.load(fh)
        self.assertEqual(roster_data["/assets/operator_hud.webp"]["name"], "RECON01")

        # Verify /api/operator/list still returns RECON01 and switching back preserves it
        status, list_payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in list_payload["items"]}
        hud_item = by_portrait["/assets/operator_hud.webp"]
        self.assertEqual(hud_item["name"], "RECON01")

        status, sel_back = self._request("POST", "/api/operator/select", hud_item)
        self.assertEqual(status, 200)
        self.assertEqual(sel_back["active"]["name"], "RECON01")

    def test_custom_active_name_persists_across_switch_and_grok_generate(self):
        os.unlink(os.path.join(self.assets_dir, "operator_hud.png"))
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")

        # Seed active.json with an explicit custom name on operator_hud.webp (no roster.json yet)
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "custom_hud",
                    "name": "SHADOW01",
                    "portrait": "/assets/operator_hud.webp",
                    "video": "/assets/operator_splash.mp4",
                    "source": "local",
                },
                fh,
            )

        # Switch away to operator_rig.png; SHADOW01 must be preserved in roster.json
        status, _ = self._request(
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

        status, list_payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in list_payload["items"]}
        self.assertEqual(by_portrait["/assets/operator_hud.webp"]["name"], "SHADOW01")

        # Also verify custom active.json name on operator_rig.png survives Grok generation
        os.unlink(os.path.join(self.assets_dir, "roster.json"))
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "custom_rig",
                    "name": "VANGUARD",
                    "portrait": "/assets/operator_rig.png",
                    "video": "",
                    "source": "local",
                },
                fh,
            )

        png_bytes = b"\x89PNG\r\n\x1a\nFAKE_GROK_PNG2"
        api_reply = json.dumps({"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}).encode("utf-8")
        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with patcher:
            status, gen_res = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "neon operator", "name": "SPECTRE", "api_key": "xai-test", "save_key": False},
            )
        self.assertEqual(status, 200)
        self.assertTrue(gen_res["ok"])

        status, list_after_gen = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait_gen = {item["portrait"]: item for item in list_after_gen["items"]}
        self.assertEqual(by_portrait_gen["/assets/operator_rig.png"]["name"], "VANGUARD")
        self.assertEqual(by_portrait_gen["/assets/operator_hud.webp"]["name"], "RECON01")

    def test_outgoing_roster_skips_missing_phantom_default_and_invalid_select_leaves_roster_unchanged(self):
        # Default setUp has operator_hud.png on disk (no operator_hud.webp, no active.json)
        status, sel_rig = self._request(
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
        self.assertTrue(sel_rig["ok"])

        roster_path = os.path.join(self.assets_dir, "roster.json")
        with open(roster_path, "r", encoding="utf-8") as fh:
            roster_before = fh.read()
        roster_data = json.loads(roster_before)
        self.assertNotIn("/assets/operator_hud.webp", roster_data)

        # /api/operator/list still defaults operator_hud.png to RECON01
        status, list_payload = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        by_portrait = {item["portrait"]: item for item in list_payload["items"]}
        self.assertEqual(by_portrait["/assets/operator_hud.png"]["name"], "RECON01")

        # Invalid select payload must leave both active.json and roster.json unchanged
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            active_before = fh.read()

        status, err_res = self._request(
            "POST",
            "/api/operator/select",
            {"portrait": "/assets/does_not_exist.png", "video": "", "source": "local"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(err_res["ok"])

        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), active_before)
        with open(roster_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), roster_before)

    def test_select_updates_active_id_across_switches_partial_renames_and_validates_explicit_id(self):
        active_path = os.path.join(self.assets_dir, "active.json")

        # Select Grok operator -> id derives from portrait filename stem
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
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active"]["id"], "grok_1700000001")
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["id"], "grok_1700000001")

        # Partial rename without portrait or id change preserves existing id
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {"name": "NOVA-1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["name"], "NOVA-1")
        self.assertEqual(payload["active"]["id"], "grok_1700000001")

        # Switching from Grok operator to RECON01 (operator_hud.png) resets id to 'default'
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
        self.assertEqual(payload["active"]["id"], "default")
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["id"], "default")

        # Switching to OPERATOR_RIG updates id to portrait stem 'operator_rig'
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
        self.assertEqual(payload["active"]["id"], "operator_rig")
        with open(active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["id"], "operator_rig")

        # Switching to canonical operator_hud.webp also sets id to 'default'
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.webp",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["id"], "default")

        # Explicit valid id is stripped and persisted; subsequent partial update preserves it
        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {
                "id": "  custom_op_42  ",
                "name": "VANGUARD",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["id"], "custom_op_42")

        status, payload = self._request(
            "POST",
            "/api/operator/select",
            {"name": "VANGUARD-2", "portrait": "/assets/operator_rig.png"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["active"]["id"], "custom_op_42")

        with open(active_path, "r", encoding="utf-8") as fh:
            before_invalid = fh.read()

        # Invalid explicit id payloads return HTTP 400 and leave active.json unchanged
        for bad_id in ("", "   ", None, 123, ["bad"], {"nested": "id"}):
            status, payload = self._request(
                "POST",
                "/api/operator/select",
                {
                    "id": bad_id,
                    "name": "RECON01",
                    "portrait": "/assets/operator_hud.png",
                    "video": "",
                    "source": "local",
                },
            )
            self.assertEqual(status, 400, f"Expected 400 for id={bad_id!r}, got {status}: {payload!r}")
            self.assertFalse(payload["ok"])
            with open(active_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before_invalid)

    def test_operator_async_request_sequencing_and_gen_status_preservation_es5(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        marker = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="
        start = html.index(marker)
        end = html.index("</script>", start)
        iife_src = html[start:end]

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for client async guard verification")

        driver = (
            "var window = {};\n"
            "var VIEW = 'hud';\n"
            "var HUD_CONS = [], HUD_HOVER = null, DRAWK = null, DW = null;\n"
            "var toasts = [], sfxLog = [], images = [];\n"
            "var pendingList = [], pendingSelect = [], pendingGen = [];\n"
            "function toast(m){ toasts.push(String(m)); }\n"
            "function sfx(k){ sfxLog.push(String(k)); }\n"
            "function esc(s){ return String(s||''); }\n"
            "function setFieldError(el,errEl,msg){ if(errEl) errEl.textContent=msg; }\n"
            "function clearFieldError(el,errEl){ if(errEl) errEl.textContent=''; }\n"
            "function requestAnimationFrame(cb){ return 1; }\n"
            "function Image(){ this.onload=null; this.onerror=null; this.src=''; images.push(this); }\n"
            "var fakeCtx = {\n"
            "  clearRect:function(){}, strokeStyle:'', lineWidth:1, beginPath:function(){}, moveTo:function(){}, lineTo:function(){}, stroke:function(){},\n"
            "  fillStyle:'', font:'', textAlign:'left', save:function(){}, restore:function(){}, fillRect:function(){},\n"
            "  drawImage:function(){}, fillText:function(){}\n"
            "};\n"
            "var cardEls = [];\n"
            "var els = {\n"
            "  opRoster: {\n"
            "    innerHTML: '',\n"
            "    querySelectorAll: function(){\n"
            "      cardEls = [];\n"
            "      var re = /data-idx=\"(\\d+)\"/g, m;\n"
            "      while((m = re.exec(this.innerHTML)) !== null){\n"
            "        (function(idx){\n"
            "          cardEls.push({ getAttribute:function(){ return idx; }, onclick:null });\n"
            "        })(m[1]);\n"
            "      }\n"
            "      return cardEls;\n"
            "    }\n"
            "  },\n"
            "  opGenStat: {textContent:''},\n"
            "  opPrompt: {value:'neon scout', addEventListener:function(){}},\n"
            "  opName: {value:'NOVA'},\n"
            "  opKey: {value:''},\n"
            "  opPromptErr: {textContent:''},\n"
            "  opGoBtn: {textContent:'GENERATE WITH GROK', disabled:false, onclick:null},\n"
            "  opBtn: {onclick:null}, opDrawer: {style:{display:'none'}}, opCycleBtn: {onclick:null},\n"
            "  opCanvas: {width:276, height:316, getContext:function(){return fakeCtx;}},\n"
            "  bootOpName: {textContent:''}, bootOpTag: {textContent:''}, bootOpStat: {textContent:''},\n"
            "  opTitle: {textContent:''}, opSrc: {textContent:''},\n"
            "  bootVid: {style:{}, getAttribute:function(){return '';}, setAttribute:function(){}, pause:function(){}, load:function(){}, play:function(){}},\n"
            "  bootOpImg: {style:{}, src:''}\n"
            "};\n"
            "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
            "var document = { querySelectorAll: function(){ return []; }, hidden: false };\n"
            "function fetch(url, opts){\n"
            "  if(url === '/api/operator/list'){\n"
            "    return new Promise(function(resolve, reject){ pendingList.push({resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  if(url === '/api/operator/select'){\n"
            "    return new Promise(function(resolve, reject){ pendingSelect.push({body:JSON.parse(opts.body), resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  if(url === '/api/operator/generate'){\n"
            "    return new Promise(function(resolve, reject){ pendingGen.push({resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  return Promise.reject(new Error('unexpected '+url));\n"
            "}\n"
            "function okJson(obj){ return {ok:true, status:200, json:function(){ return Promise.resolve(obj); }}; }\n"
            "function errJson(st, obj){ return {ok:false, status:st, json:function(){ return Promise.resolve(obj); }}; }\n"
            + iife_src
            + "\n"
            "var OP_RECON = {id:'default', name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'};\n"
            "var OP_RIG = {id:'operator_rig', name:'OPERATOR_RIG', portrait:'/assets/operator_rig.png', video:'', source:'local'};\n"
            "var OP_GROK = {id:'grok_1700000001', name:'SPECTRE', portrait:'/assets/grok_1700000001.png', video:'', source:'grok'};\n"
            "var OP_NOVA = {id:'grok_1700000099_abcd1234', name:'NOVA', portrait:'/assets/grok_1700000099_abcd1234.png', video:'', source:'grok'};\n"
            "var ITEMS = [OP_RECON, OP_RIG, OP_GROK];\n"
            "function flush(){ return new Promise(function(r){ setTimeout(r, 20); }); }\n"
            "var out = {};\n"
            "// 1. Initial loadOperators resolves\n"
            "pendingList.shift().resolve(okJson({active:OP_RECON, items:ITEMS, grok_ready:true}));\n"
            "flush().then(function(){\n"
            "  out.initTitle = els.opTitle.textContent;\n"
            "  // 2. Out-of-order selectOperator: select OP_RIG (slow), then select OP_GROK (fast)\n"
            "  toasts = []; sfxLog = [];\n"
            "  cardEls[1].onclick();\n"
            "  cardEls[2].onclick();\n"
            "  var reqRig = pendingSelect.shift();\n"
            "  var reqGrok = pendingSelect.shift();\n"
            "  reqGrok.resolve(okJson({ok:true, active:OP_GROK}));\n"
            "  return flush().then(function(){\n"
            "    out.afterFastSelect = els.opTitle.textContent;\n"
            "    // Now slow earlier select resolves late -> must be ignored\n"
            "    reqRig.resolve(okJson({ok:true, active:OP_RIG}));\n"
            "    return flush();\n"
            "  });\n"
            "}).then(function(){\n"
            "  out.afterStaleSelect = els.opTitle.textContent;\n"
            "  out.toastsAfterOutOfOrderSelect = toasts.slice();\n"
            "  // 3. Out-of-order loadOperators vs selectOperator: openOpDrawer (slow list), then select OP_RIG (fast)\n"
            "  window.openOpDrawer();\n"
            "  var slowList = pendingList.shift();\n"
            "  cardEls[1].onclick();\n"
            "  var fastSel = pendingSelect.shift();\n"
            "  fastSel.resolve(okJson({ok:true, active:OP_RIG}));\n"
            "  return flush().then(function(){\n"
            "    out.afterSelectOverList = els.opTitle.textContent;\n"
            "    // Slow list returns stale OP_RECON -> must be ignored\n"
            "    slowList.resolve(okJson({active:OP_RECON, items:ITEMS, grok_ready:true}));\n"
            "    return flush();\n"
            "  });\n"
            "}).then(function(){\n"
            "  out.afterStaleList = els.opTitle.textContent;\n"
            "  // 4. Pre-existing loadOperators resolving after opGoBtn starts synthesis must NOT overwrite #opGenStat\n"
            "  window.openOpDrawer();\n"
            "  var preGenList = pendingList.shift();\n"
            "  els.opGoBtn.onclick();\n"
            "  out.statOnGenStart = els.opGenStat.textContent;\n"
            "  preGenList.resolve(okJson({active:OP_RIG, items:ITEMS, grok_ready:true}));\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.statAfterPreGenList = els.opGenStat.textContent;\n"
            "  // 5. Reopening drawer while generating (both 200 and 500) must preserve #opGenStat\n"
            "  window.openOpDrawer();\n"
            "  pendingList.shift().resolve(okJson({active:OP_RIG, items:ITEMS, grok_ready:true}));\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.statAfterReopenOk = els.opGenStat.textContent;\n"
            "  window.openOpDrawer();\n"
            "  pendingList.shift().resolve(errJson(500, {ok:false, err:'boom'}));\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.statAfterReopenErr = els.opGenStat.textContent;\n"
            "  // 6. Generation completion supersedes an earlier in-flight selectOperator\n"
            "  cardEls[0].onclick();\n"
            "  var staleSelectBeforeGenDone = pendingSelect.shift();\n"
            "  pendingGen.shift().resolve(okJson({ok:true, active:OP_NOVA}));\n"
            "  return flush().then(function(){\n"
            "    out.titleRightAfterGen = els.opTitle.textContent;\n"
            "    out.statRightAfterGen = els.opGenStat.textContent;\n"
            "    // Resolve the stale select started before generation completed -> must be ignored\n"
            "    staleSelectBeforeGenDone.resolve(okJson({ok:true, active:OP_RECON}));\n"
            "    // Resolve the post-gen loadOperators(true)\n"
            "    var postGenList = pendingList.shift();\n"
            "    postGenList.resolve(okJson({active:OP_NOVA, items:ITEMS.concat([OP_NOVA]), grok_ready:true}));\n"
            "    return flush();\n"
            "  });\n"
            "}).then(function(){\n"
            "  out.titleFinalAfterGen = els.opTitle.textContent;\n"
            "  out.statFinalAfterGen = els.opGenStat.textContent;\n"
            "  console.log(JSON.stringify(out));\n"
            "});\n"
        )

        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["initTitle"], "OP · RECON01")
        self.assertEqual(out["afterFastSelect"], "OP · SPECTRE")
        self.assertEqual(out["afterStaleSelect"], "OP · SPECTRE")
        self.assertEqual(out["toastsAfterOutOfOrderSelect"], ["operator SPECTRE"])
        self.assertEqual(out["afterSelectOverList"], "OP · OPERATOR_RIG")
        self.assertEqual(out["afterStaleList"], "OP · OPERATOR_RIG")
        self.assertEqual(out["statOnGenStart"], "CALLING XAI GROK IMAGINE...")
        self.assertEqual(out["statAfterPreGenList"], "CALLING XAI GROK IMAGINE...")
        self.assertEqual(out["statAfterReopenOk"], "CALLING XAI GROK IMAGINE...")
        self.assertEqual(out["statAfterReopenErr"], "CALLING XAI GROK IMAGINE...")
        self.assertEqual(out["titleRightAfterGen"], "OP · NOVA")
        self.assertEqual(out["statRightAfterGen"], "SYNTH LOCKED · NOVA")
        self.assertEqual(out["titleFinalAfterGen"], "OP · NOVA")
        self.assertEqual(out["statFinalAfterGen"], "SYNTH LOCKED · NOVA")

    def test_generate_ssrf_blocks_private_ips_allowlist_mismatches_and_final_url_and_sanitizes_xai_errors(self):
        # 1) Direct non-public IP literals and localhost must be rejected before opening
        blocked_literals = (
            "https://127.0.0.1/secret.png",
            "https://10.0.0.1/secret.png",
            "https://172.16.0.1/secret.png",
            "https://192.168.1.1/secret.png",
            "https://169.254.169.254/latest/meta-data",
            "https://224.0.0.1/multicast.png",
            "https://0.0.0.0/unspec.png",
            "https://240.0.0.1/reserved.png",
            "https://[::1]/loopback.png",
            "https://[::ffff:127.0.0.1]/mapped.png",
            "https://localhost/local.png",
            "https://user:pass@93.184.216.34/creds.png",
        )
        for bad_url in blocked_literals:
            with self.subTest(bad_url=bad_url):
                api_reply = json.dumps({"data": [{"url": bad_url}]}).encode("utf-8")
                patcher, calls = self._patch_external_urlopen(
                    lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
                )
                with patcher:
                    st, payload = self._request(
                        "POST",
                        "/api/operator/generate",
                        {"prompt": "recon", "api_key": "xai-test", "save_key": False},
                    )
                self.assertEqual(st, 200)
                self.assertEqual(payload, {"ok": False, "err": "invalid image url"})
                self.assertEqual(len(calls), 1, f"Must not fetch SSRF URL {bad_url!r}")

        # 2) Hostname resolving to private/mixed IP or failing DNS must be rejected before opening
        dns_cases = (
            ("private_dns", [(2, 1, 6, "", ("10.1.2.3", 443))]),
            ("mixed_public_and_private", [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("169.254.169.254", 443))]),
            ("ipv6_link_local", [(10, 1, 6, "", ("fe80::1", 443, 0, 0))]),
        )
        for label, resolved in dns_cases:
            with self.subTest(dns_case=label):
                img_url = "https://img.x.ai/op.png"
                api_reply = json.dumps({"data": [{"url": img_url}]}).encode("utf-8")
                patcher, calls = self._patch_external_urlopen(
                    lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
                )
                with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=resolved):
                    st, payload = self._request(
                        "POST",
                        "/api/operator/generate",
                        {"prompt": "recon", "api_key": "xai-test", "save_key": False},
                    )
                self.assertEqual(st, 200)
                self.assertEqual(payload, {"ok": False, "err": "invalid image url"})
                self.assertEqual(len(calls), 1)

        # 3) Host allowlist blocks non-allowlisted public hosts and permits allowlisted hosts
        public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(deck_server, "OP_IMAGE_ALLOWED_HOSTS", ("img.x.ai",)), \
             mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            self.assertFalse(deck_server._validate_op_image_url("https://evil.example/a.png"))
            self.assertTrue(deck_server._validate_op_image_url("https://img.x.ai/a.png"))
            self.assertTrue(deck_server._validate_op_image_url("https://cdn.img.x.ai/a.png"))

        # 4) Post-response final_url pointing to a private IP is rejected
        img_url = "https://img.x.ai/hop.png"
        api_reply = json.dumps({"data": [{"url": img_url}]}).encode("utf-8")
        png_bytes = b"\x89PNG\r\n\x1a\nHOPDATA"
        patcher, calls = self._patch_external_urlopen(
            lambda target, req, *a, **kw: (
                self._make_fake_url_resp(png_bytes, url="https://127.0.0.1/internal.png")
                if target == img_url
                else self._make_fake_url_resp(api_reply)
            )
        )
        with patcher, mock.patch.object(deck_server, "_resolve_op_image_host", return_value=public_dns):
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-test", "save_key": False},
            )
        self.assertEqual(st, 200)
        self.assertEqual(payload, {"ok": False, "err": "invalid image url"})
        self.assertEqual(len(calls), 2)

        # 5) Unexpected xAI request exception is sanitized and logged server-side
        def _xai_boom(target, req, *a, **kw):
            raise RuntimeError("secret-xai-internal-proxy:9999 connection reset")

        patcher, _ = self._patch_external_urlopen(_xai_boom)
        with patcher, self.assertLogs("deck_server", level="ERROR") as cm:
            st, payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "recon", "api_key": "xai-test", "save_key": False},
            )
        self.assertEqual(st, 200)
        self.assertEqual(payload, {"ok": False, "err": "xAI request failed"})
        self.assertNotIn("secret-xai-internal-proxy", payload["err"])
        self.assertTrue(any("secret-xai-internal-proxy" in msg for msg in cm.output))


if __name__ == "__main__":
    unittest.main()
