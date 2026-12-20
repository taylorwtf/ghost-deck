#!/usr/bin/env python3
"""Unit and integration tests for operator roster source metadata, asset validation, and active.json sanitization."""

import base64
import io
import json
import os
import re
import shutil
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

    def test_generate_rejects_concurrent_request_with_409_and_releases_lock(self):
        real_urlopen = urllib.request.urlopen
        entered = threading.Event()
        release = threading.Event()
        png_bytes = b"\x89PNG\r\n\x1a\nFAKE1"
        xai_resp_body = json.dumps({
            "data": [{"b64_json": base64.b64encode(png_bytes).decode("ascii")}]
        }).encode("utf-8")

        class _FakeResp:
            def __init__(self, payload):
                self._buf = io.BytesIO(payload)

            def read(self):
                return self._buf.read()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        fail_mode = {"raise": False}

        def fake_urlopen(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url.startswith("https://api.x.ai/"):
                if fail_mode["raise"]:
                    raise RuntimeError("simulated xai timeout")
                entered.set()
                release.wait(timeout=5)
                return _FakeResp(xai_resp_body)
            return real_urlopen(req, *args, **kwargs)

        first_result = {}

        def run_first():
            first_result["res"] = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "cyberpunk scout", "name": "SCOUT01", "api_key": "test-xai-key"},
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            t = threading.Thread(target=run_first, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=5), "First request did not enter xAI call")

            status2, payload2 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "duplicate click", "name": "SCOUT02", "api_key": "test-xai-key"},
            )
            self.assertEqual(status2, 409)
            self.assertEqual(
                payload2,
                {"ok": False, "err": "operator generation already in progress"},
            )

            release.set()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            status1, payload1 = first_result["res"]
            self.assertEqual(status1, 200)
            self.assertTrue(payload1["ok"])
            self.assertEqual(payload1["active"]["name"], "SCOUT01")

            # Verify lock is also released when xAI errors out
            fail_mode["raise"] = True
            status_err, payload_err = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "error case", "name": "ERR01", "api_key": "test-xai-key"},
            )
            self.assertEqual(status_err, 200)
            self.assertFalse(payload_err["ok"])
            self.assertIn("simulated xai timeout", payload_err["err"])

            # Subsequent request succeeds (lock was not deadlocked)
            fail_mode["raise"] = False
            status_after, payload_after = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "after error", "name": "RECOVER01", "api_key": "test-xai-key"},
            )
            self.assertEqual(status_after, 200)
            self.assertTrue(payload_after["ok"])
            self.assertEqual(payload_after["active"]["name"], "RECOVER01")

    def test_generate_same_second_produces_distinct_collision_safe_filenames(self):
        real_urlopen = urllib.request.urlopen
        payloads = [b"\x89PNG\r\n\x1a\nFIRST_IMG", b"\x89PNG\r\n\x1a\nSECOND_IMG"]
        idx = {"n": 0}

        class _FakeResp:
            def __init__(self, data):
                self._buf = io.BytesIO(data)

            def read(self):
                return self._buf.read()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_urlopen(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url.startswith("https://api.x.ai/"):
                raw = payloads[idx["n"]]
                idx["n"] += 1
                body = json.dumps({
                    "data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]
                }).encode("utf-8")
                return _FakeResp(body)
            return real_urlopen(req, *args, **kwargs)

        fixed_ts = 1700000123.75
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             mock.patch.object(deck_server.time, "time", return_value=fixed_ts):
            s1, p1 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "first portrait", "name": "ALPHA", "api_key": "test-xai-key"},
            )
            s2, p2 = self._request(
                "POST",
                "/api/operator/generate",
                {"prompt": "second portrait", "name": "BRAVO", "api_key": "test-xai-key"},
            )

        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertTrue(p1["ok"])
        self.assertTrue(p2["ok"])

        a1, a2 = p1["active"], p2["active"]
        self.assertRegex(a1["portrait"], r"^/assets/grok_1700000123_[0-9a-f]{6}\.png$")
        self.assertRegex(a2["portrait"], r"^/assets/grok_1700000123_[0-9a-f]{6}\.png$")
        self.assertRegex(a1["id"], r"^grok_1700000123_[0-9a-f]{6}$")
        self.assertRegex(a2["id"], r"^grok_1700000123_[0-9a-f]{6}$")
        self.assertEqual(a1["portrait"], f"/assets/{a1['id']}.png")
        self.assertEqual(a2["portrait"], f"/assets/{a2['id']}.png")
        self.assertNotEqual(a1["portrait"], a2["portrait"])
        self.assertNotEqual(a1["id"], a2["id"])

        f1 = os.path.join(self.assets_dir, os.path.basename(a1["portrait"]))
        f2 = os.path.join(self.assets_dir, os.path.basename(a2["portrait"]))
        with open(f1, "rb") as fh:
            self.assertEqual(fh.read(), payloads[0])
        with open(f2, "rb") as fh:
            self.assertEqual(fh.read(), payloads[1])

    def test_op_go_button_es5_guard_and_status_preservation(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Verify #opGoBtn is a native <button type="button"> with disabled CSS & font inheritance
        self.assertIn('<button type="button" class="btn op-go" id="opGoBtn">GENERATE WITH GROK</button>', html)
        self.assertNotIn('<span class="btn op-go" id="opGoBtn">', html)
        self.assertRegex(html, r"\.btn\.op-go\{[^}]*font-family:inherit")
        self.assertIn(".btn.op-go:disabled", html)

        # Extract opGenerating + loadOperators and opGoBtn.onclick handler
        lo_start = html.index("var opGenerating=false;")
        lo_end = html.index("loadOperators();", lo_start)
        load_src = html[lo_start:lo_end]

        go_start = html.index('var go=$("opGoBtn");')
        go_end = html.index("// Reactive 2D Canvas Operator Rig", go_start)
        go_src = html[go_start:go_end]

        combined_src = load_src + "\n" + go_src

        # Strict ES5 verification (Chrome 56 WebView)
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\.finally\s*\(", "Promise.prototype.finally"),
        ]:
            self.assertIsNone(
                re.search(pattern, combined_src),
                f"ES5 violation ({label}) found in operator generation UI code",
            )

        node_bin = shutil.which("node")
        if node_bin:
            driver = (
                "var OP_STATE = {active: null, items: [], grok_ready: false};\n"
                "var applied = [], toasts = [], sfxLog = [], fieldErrs = [];\n"
                "function applyOperator(op) { OP_STATE.active = op; applied.push(op); }\n"
                "function renderRoster() {}\n"
                "function sfx(name) { sfxLog.push(name); }\n"
                "function toast(msg) { toasts.push(msg); }\n"
                "function setFieldError(inp, errEl, msg) { if (errEl) errEl.textContent = msg; fieldErrs.push(msg); }\n"
                "function clearFieldError(inp, errEl) { if (errEl) errEl.textContent = ''; }\n"
                "function makeEl(init) {\n"
                "  var attrs = {};\n"
                "  var obj = Object.assign({\n"
                "    textContent: '', value: '', disabled: false,\n"
                "    setAttribute: function(k, v) { attrs[k] = String(v); },\n"
                "    getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },\n"
                "    removeAttribute: function(k) { delete attrs[k]; }\n"
                "  }, init || {});\n"
                "  return obj;\n"
                "}\n"
                "var els = {\n"
                "  opGoBtn: makeEl({textContent: 'GENERATE WITH GROK'}),\n"
                "  opPrompt: makeEl({value: 'cyberpunk recon'}),\n"
                "  opName: makeEl({value: 'VANGUARD'}),\n"
                "  opKey: makeEl({value: ''}),\n"
                "  opGenStat: makeEl({textContent: 'READY'}),\n"
                "  opPromptErr: makeEl({textContent: ''})\n"
                "};\n"
                "function $(id) { return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                "var genCalls = [], listCalls = [];\n"
                "var nextGenHandler = null;\n"
                "function fetch(url, opts) {\n"
                "  if (url === '/api/operator/generate') {\n"
                "    genCalls.push({url: url, opts: opts});\n"
                "    return nextGenHandler();\n"
                "  }\n"
                "  if (url === '/api/operator/list') {\n"
                "    listCalls.push(url);\n"
                "    return Promise.resolve({\n"
                "      ok: true, status: 200,\n"
                "      json: function() {\n"
                "        return Promise.resolve({grok_ready: true, items: [], active: OP_STATE.active});\n"
                "      }\n"
                "    });\n"
                "  }\n"
                "  return Promise.reject(new Error('unexpected url ' + url));\n"
                "}\n"
                + combined_src
                + "\n"
                "function flush() { return new Promise(function(r) { setTimeout(r, 15); }); }\n"
                "var resolveGen1;\n"
                "nextGenHandler = function() { return new Promise(function(r) { resolveGen1 = r; }); };\n"
                "els.opGoBtn.onclick();\n"
                "var duringBusy = {\n"
                "  disabled: els.opGoBtn.disabled,\n"
                "  ariaBusy: els.opGoBtn.getAttribute('aria-busy'),\n"
                "  btnText: els.opGoBtn.textContent,\n"
                "  stat: els.opGenStat.textContent,\n"
                "  genCountAfter1: genCalls.length\n"
                "};\n"
                "els.opGoBtn.onclick();\n"
                "var genCountAfter2 = genCalls.length;\n"
                "loadOperators();\n"
                "flush().then(function() {\n"
                "  var statWhileGenerating = els.opGenStat.textContent;\n"
                "  resolveGen1({\n"
                "    ok: true, status: 200,\n"
                "    json: function() {\n"
                "      return Promise.resolve({\n"
                "        ok: true,\n"
                "        active: {name: 'VANGUARD', portrait: '/assets/grok_1700000123_abcdef.png', video: '', source: 'grok'}\n"
                "      });\n"
                "    }\n"
                "  });\n"
                "  return flush().then(function() {\n"
                "    var afterSuccess = {\n"
                "      disabled: els.opGoBtn.disabled,\n"
                "      ariaBusy: els.opGoBtn.getAttribute('aria-busy'),\n"
                "      btnText: els.opGoBtn.textContent,\n"
                "      stat: els.opGenStat.textContent,\n"
                "      listCount: listCalls.length\n"
                "    };\n"
                "    loadOperators();\n"
                "    return flush().then(function() {\n"
                "      var statAfterIdleLoad = els.opGenStat.textContent;\n"
                "      nextGenHandler = function() {\n"
                "        return Promise.resolve({\n"
                "          ok: false, status: 409,\n"
                "          json: function() { return Promise.resolve({ok: false, err: 'operator generation already in progress'}); }\n"
                "        });\n"
                "      };\n"
                "      els.opGoBtn.onclick();\n"
                "      return flush().then(function() {\n"
                "        var after409 = {\n"
                "          disabled: els.opGoBtn.disabled,\n"
                "          ariaBusy: els.opGoBtn.getAttribute('aria-busy'),\n"
                "          btnText: els.opGoBtn.textContent,\n"
                "          stat: els.opGenStat.textContent,\n"
                "          err: els.opPromptErr.textContent\n"
                "        };\n"
                "        nextGenHandler = function() { return Promise.reject(new Error('offline')); };\n"
                "        els.opGoBtn.onclick();\n"
                "        return flush().then(function() {\n"
                "          var afterNetErr = {\n"
                "            disabled: els.opGoBtn.disabled,\n"
                "            ariaBusy: els.opGoBtn.getAttribute('aria-busy'),\n"
                "            btnText: els.opGoBtn.textContent,\n"
                "            stat: els.opGenStat.textContent\n"
                "          };\n"
                "          console.log(JSON.stringify({\n"
                "            duringBusy: duringBusy,\n"
                "            genCountAfter2: genCountAfter2,\n"
                "            statWhileGenerating: statWhileGenerating,\n"
                "            afterSuccess: afterSuccess,\n"
                "            statAfterIdleLoad: statAfterIdleLoad,\n"
                "            after409: after409,\n"
                "            afterNetErr: afterNetErr\n"
                "          }));\n"
                "        });\n"
                "      });\n"
                "    });\n"
                "  });\n"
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
            self.assertTrue(out["duringBusy"]["disabled"])
            self.assertEqual(out["duringBusy"]["ariaBusy"], "true")
            self.assertEqual(out["duringBusy"]["btnText"], "SYNTHESIZING...")
            self.assertEqual(out["duringBusy"]["stat"], "CALLING XAI GROK IMAGINE...")
            self.assertEqual(out["duringBusy"]["genCountAfter1"], 1)
            self.assertEqual(out["genCountAfter2"], 1)
            self.assertEqual(out["statWhileGenerating"], "CALLING XAI GROK IMAGINE...")

            self.assertFalse(out["afterSuccess"]["disabled"])
            self.assertIsNone(out["afterSuccess"]["ariaBusy"])
            self.assertEqual(out["afterSuccess"]["btnText"], "GENERATE WITH GROK")
            self.assertEqual(out["afterSuccess"]["stat"], "SYNTH LOCKED · VANGUARD")
            self.assertGreaterEqual(out["afterSuccess"]["listCount"], 2)

            self.assertEqual(out["statAfterIdleLoad"], "GROK KEY ARMED · AUTO-KEYS TO #000000")

            self.assertFalse(out["after409"]["disabled"])
            self.assertIsNone(out["after409"]["ariaBusy"])
            self.assertEqual(out["after409"]["btnText"], "GENERATE WITH GROK")
            self.assertEqual(out["after409"]["stat"], "operator generation already in progress")
            self.assertEqual(out["after409"]["err"], "operator generation already in progress")

            self.assertFalse(out["afterNetErr"]["disabled"])
            self.assertIsNone(out["afterNetErr"]["ariaBusy"])
            self.assertEqual(out["afterNetErr"]["btnText"], "GENERATE WITH GROK")
            self.assertEqual(out["afterNetErr"]["stat"], "NETWORK ERROR")


if __name__ == "__main__":
    unittest.main()
