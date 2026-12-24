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

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=60):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                raw = responses[call_idx["n"]]
                call_idx["n"] += 1
                return _FakeResp(raw)
            return real_urlopen(req, timeout=timeout)

        real_urlopen = urllib.request.urlopen
        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), mock.patch(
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
            def read(self):
                return json.dumps(
                    {"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\nOK").decode("ascii")}]}
                ).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        real_urlopen = urllib.request.urlopen

        def _fake_urlopen(req, timeout=60):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                xai_calls["n"] += 1
                started.set()
                release.wait(timeout=5)
                return _SlowResp()
            return real_urlopen(req, timeout=timeout)

        first_result = {}

        def _run_first():
            first_result["res"] = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "first prompt", "name": "ALPHA", "api_key": "test-key", "save_key": False},
            )

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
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

    def test_concurrent_select_and_generate_serialize_state_and_do_not_block_on_xai(self):
        self.assertIsInstance(deck_server._OP_ROSTER_LOCK, type(threading.RLock()))

        png_bytes = b"\x89PNG\r\n\x1a\nCONCURRENT_OK"
        api_reply = json.dumps(
            {"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}
        ).encode("utf-8")

        xai_started = threading.Event()
        xai_release = threading.Event()

        def _slow_xai(target, req, *a, **kw):
            xai_started.set()
            xai_release.wait(timeout=5)
            return self._make_fake_url_resp(api_reply)

        gen_result = {}

        def _run_gen():
            gen_result["res"] = self._request(
                "POST",
                "/api/operator/generate",
                {
                    "prompt": "stealth cyber recon",
                    "name": "PHANTOM",
                    "api_key": "test-key",
                    "save_key": False,
                },
            )

        patcher, _ = self._patch_external_urlopen(_slow_xai)
        with patcher:
            t_gen = threading.Thread(target=_run_gen)
            t_gen.start()
            self.assertTrue(xai_started.wait(timeout=5), "generate did not reach xAI")

            # While generate waits on xAI network I/O, list and select must not block
            st_list, list_payload = self._request("GET", "/api/operator/list")
            self.assertEqual(st_list, 200)
            self.assertIn("active", list_payload)

            st_sel, sel_payload = self._request(
                "POST",
                "/api/operator/select",
                {
                    "name": "RIG_LIVE",
                    "portrait": "/assets/operator_rig.png",
                    "video": "",
                    "source": "local",
                },
            )
            self.assertEqual(st_sel, 200)
            self.assertTrue(sel_payload["ok"])
            self.assertEqual(sel_payload["active"]["name"], "RIG_LIVE")

            # Now test serialization of concurrent commit between generate and select
            orig_write_active = deck_server._write_op_active
            orig_upsert = deck_server._upsert_op_roster
            commit_in_flight = threading.Event()
            overlap_detected = []
            state_guard = threading.Lock()
            active_writers = {"n": 0}

            def _tracked_write_active(adir, data):
                with state_guard:
                    active_writers["n"] += 1
                    if active_writers["n"] > 1:
                        overlap_detected.append("overlap_on_write_active")
                commit_in_flight.set()
                orig_write_active(adir, data)

            def _tracked_upsert(adir, entry):
                try:
                    orig_upsert(adir, entry)
                finally:
                    with state_guard:
                        active_writers["n"] -= 1

            select_results = []
            select_errors = []

            def _run_select(payload):
                try:
                    select_results.append(self._request("POST", "/api/operator/select", payload))
                except Exception as exc:
                    select_errors.append(exc)

            with mock.patch.object(deck_server, "_write_op_active", side_effect=_tracked_write_active), mock.patch.object(
                deck_server, "_upsert_op_roster", side_effect=_tracked_upsert
            ):
                xai_release.set()
                t_sel1 = threading.Thread(
                    target=_run_select,
                    args=(
                        {
                            "name": "HUD_CONC",
                            "portrait": "/assets/operator_hud.png",
                            "video": "/assets/operator_splash.mp4",
                            "source": "local",
                        },
                    ),
                )
                t_sel2 = threading.Thread(
                    target=_run_select,
                    args=(
                        {
                            "name": "GROK_CONC",
                            "portrait": "/assets/grok_1700000001.png",
                            "video": "",
                            "source": "grok",
                        },
                    ),
                )
                t_sel1.start()
                t_sel2.start()
                t_gen.join(timeout=5)
                t_sel1.join(timeout=5)
                t_sel2.join(timeout=5)

        self.assertEqual(select_errors, [])
        self.assertEqual(overlap_detected, [])
        self.assertEqual(len(select_results), 2)
        for st, pl in select_results:
            self.assertEqual(st, 200)
            self.assertTrue(pl["ok"])

        st_gen, pl_gen = gen_result["res"]
        self.assertEqual(st_gen, 200)
        self.assertTrue(pl_gen["ok"])

        # Verify active.json and roster.json are valid and consistent
        with open(os.path.join(self.assets_dir, "active.json"), "r", encoding="utf-8") as fh:
            final_active = json.load(fh)
        with open(os.path.join(self.assets_dir, "roster.json"), "r", encoding="utf-8") as fh:
            final_roster = json.load(fh)

        self.assertIn(final_active["portrait"], final_roster)
        self.assertEqual(final_roster[final_active["portrait"]]["name"], final_active["name"])
        self.assertEqual(final_roster[final_active["portrait"]]["id"], final_active["id"])
        self.assertIn(pl_gen["active"]["portrait"], final_roster)
        self.assertEqual(final_roster[pl_gen["active"]["portrait"]]["name"], "PHANTOM")
        self.assertEqual(final_roster["/assets/operator_hud.png"]["name"], "HUD_CONC")
        self.assertEqual(final_roster["/assets/grok_1700000001.png"]["name"], "GROK_CONC")

    def test_select_portrait_switch_syncs_id_and_restores_prompt_from_roster(self):
        png_bytes = b"\x89PNG\r\n\x1a\nMETA_SYNC_PNG"
        api_reply = json.dumps(
            {"data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]}
        ).encode("utf-8")

        patcher, _ = self._patch_external_urlopen(
            lambda target, req, *a, **kw: self._make_fake_url_resp(api_reply)
        )
        with patcher:
            st_gen, gen_payload = self._request(
                "POST",
                "/api/operator/generate",
                {
                    "prompt": "cyberpunk orbital recon",
                    "name": "VALKYRIE",
                    "api_key": "test-key",
                    "save_key": False,
                },
            )
        self.assertEqual(st_gen, 200)
        self.assertTrue(gen_payload["ok"])
        grok_id = gen_payload["active"]["id"]
        grok_portrait = gen_payload["active"]["portrait"]
        self.assertTrue(grok_id.startswith("grok_"))

        # roster.json must persist id and prompt
        with open(os.path.join(self.assets_dir, "roster.json"), "r", encoding="utf-8") as fh:
            roster = json.load(fh)
        self.assertEqual(roster[grok_portrait]["id"], grok_id)
        self.assertEqual(roster[grok_portrait]["prompt"], "cyberpunk orbital recon")

        # Switching to default HUD portrait resets id to 'default' and removes prompt
        st, sel_hud = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_hud["active"]["id"], "default")
        self.assertNotIn("prompt", sel_hud["active"])

        # Switching to a local portrait without saved id uses the filename stem
        st, sel_rig = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RIG_UNIT",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_rig["active"]["id"], "operator_rig")
        self.assertNotIn("prompt", sel_rig["active"])

        # Switching back to the Grok operator restores saved id and prompt from roster.json
        st, sel_grok = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "VALKYRIE",
                "portrait": grok_portrait,
                "video": "",
                "source": "grok",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_grok["active"]["id"], grok_id)
        self.assertEqual(sel_grok["active"]["prompt"], "cyberpunk orbital recon")

        # Partial select keeping the same portrait retains current id and prompt
        st, sel_partial = self._request(
            "POST",
            "/api/operator/select",
            {"name": "VALKYRIE-MK2"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_partial["active"]["name"], "VALKYRIE-MK2")
        self.assertEqual(sel_partial["active"]["portrait"], grok_portrait)
        self.assertEqual(sel_partial["active"]["id"], grok_id)
        self.assertEqual(sel_partial["active"]["prompt"], "cyberpunk orbital recon")

        # Switching with an explicit payload id persists it and restores it on later switches
        st, sel_custom = self._request(
            "POST",
            "/api/operator/select",
            {
                "id": "custom_rig_07",
                "name": "RIG_07",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_custom["active"]["id"], "custom_rig_07")
        self.assertNotIn("prompt", sel_custom["active"])

        st, _ = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RECON01",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
        )
        self.assertEqual(st, 200)

        st, sel_custom_again = self._request(
            "POST",
            "/api/operator/select",
            {
                "name": "RIG_07",
                "portrait": "/assets/operator_rig.png",
                "video": "",
                "source": "local",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(sel_custom_again["active"]["id"], "custom_rig_07")

    def test_unreadable_and_non_utf8_xai_key_handled_cleanly(self):
        key_file = os.path.join(self.tmpdir, "xai.key")

        # 1. Non-UTF-8 bytes in xai.key
        with open(key_file, "wb") as fh:
            fh.write(b"\xff\xfe\x80\x81invalid-utf8")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XAI_API_KEY", None)
            st_list, list_payload = self._request("GET", "/api/operator/list")
            self.assertEqual(st_list, 200)
            self.assertFalse(list_payload["grok_ready"])

            st_gen, gen_payload = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyber scout"},
            )
            self.assertEqual(st_gen, 200)
            self.assertFalse(gen_payload["ok"])
            self.assertTrue(gen_payload.get("needs_key"))

        # With XAI_API_KEY set in env, unreadable/corrupt xai.key must still report grok_ready: True
        with mock.patch.dict(os.environ, {"XAI_API_KEY": "env-xai-key"}, clear=False):
            st_list, list_payload = self._request("GET", "/api/operator/list")
            self.assertEqual(st_list, 200)
            self.assertTrue(list_payload["grok_ready"])

        # 2. Unreadable xai.key (chmod 0o000 / OSError)
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("xai-unreadable-key\n")
        os.chmod(key_file, 0o000)
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XAI_API_KEY", None)
                if os.geteuid() == 0:
                    with mock.patch("builtins.open", side_effect=PermissionError("denied")):
                        self.assertEqual(deck_server._read_op_key(key_file), "")
                else:
                    st_list, list_payload = self._request("GET", "/api/operator/list")
                    self.assertEqual(st_list, 200)
                    self.assertFalse(list_payload["grok_ready"])

                    st_gen, gen_payload = self._request(
                        "POST",
                        "/api/operator/generate",
                        {"prompt": "cyber scout"},
                    )
                    self.assertEqual(st_gen, 200)
                    self.assertFalse(gen_payload["ok"])
                    self.assertTrue(gen_payload.get("needs_key"))

            with mock.patch.dict(os.environ, {"XAI_API_KEY": "env-xai-key"}, clear=False):
                st_list, list_payload = self._request("GET", "/api/operator/list")
                self.assertEqual(st_list, 200)
                self.assertTrue(list_payload["grok_ready"])
        finally:
            os.chmod(key_file, 0o600)


if __name__ == "__main__":
    unittest.main()
