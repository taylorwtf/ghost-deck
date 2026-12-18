#!/usr/bin/env python3
"""Unit and HTTP integration tests for Ghost Deck asset range serving, media allowlist, and operator selection API."""

import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestByteRangeParserUnit(unittest.TestCase):
    def test_closed_open_and_suffix_ranges(self):
        self.assertEqual(deck_server._parse_byte_range("bytes=0-99", 1000), ("partial", 0, 99))
        self.assertEqual(deck_server._parse_byte_range("bytes=500-", 1000), ("partial", 500, 999))
        self.assertEqual(deck_server._parse_byte_range("bytes=-500", 1000), ("partial", 500, 999))
        self.assertEqual(deck_server._parse_byte_range("bytes=-2000", 1000), ("partial", 0, 999))
        self.assertEqual(deck_server._parse_byte_range("bytes=900-5000", 1000), ("partial", 900, 999))

    def test_unsatisfiable_ranges(self):
        self.assertEqual(deck_server._parse_byte_range("bytes=1000-", 1000), ("unsatisfiable", None, None))
        self.assertEqual(deck_server._parse_byte_range("bytes=9999-", 1000), ("unsatisfiable", None, None))
        self.assertEqual(deck_server._parse_byte_range("bytes=500-100", 1000), ("unsatisfiable", None, None))
        self.assertEqual(deck_server._parse_byte_range("bytes=-0", 1000), ("unsatisfiable", None, None))
        self.assertEqual(deck_server._parse_byte_range("bytes=0-0", 0), ("unsatisfiable", None, None))
        self.assertEqual(deck_server._parse_byte_range("bytes=-10", 0), ("unsatisfiable", None, None))

    def test_malformed_and_multirange_fallback_to_full(self):
        for hdr in ("", None, "items=0-10", "bytes=", "bytes=-", "bytes=abc-def", "bytes=0-10,20-30", "bytes=1-2-3"):
            kind, _, _ = deck_server._parse_byte_range(hdr, 1000)
            self.assertEqual(kind, "full", f"Expected full fallback for {hdr!r}")


class TestDeckServerAssetsAndOperator(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_assets_test_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(self.assets_dir, exist_ok=True)

        # Create deterministic 1000-byte media payload for range verification
        self.mp4_data = bytes((i % 251 for i in range(1000)))
        with open(os.path.join(self.assets_dir, "operator_splash.mp4"), "wb") as fh:
            fh.write(self.mp4_data)

        self.png_data = b"\x89PNG\r\n\x1a\n" + b"A" * 120
        with open(os.path.join(self.assets_dir, "operator_hud.png"), "wb") as fh:
            fh.write(self.png_data)
        with open(os.path.join(self.assets_dir, "operator_rig.jpg"), "wb") as fh:
            fh.write(b"\xff\xd8\xff\xe0" + b"B" * 64)
        with open(os.path.join(self.assets_dir, "operator_alt.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")
        with open(os.path.join(self.assets_dir, "empty.mp4"), "wb") as fh:
            fh.write(b"")

        # Sensitive / non-media files that MUST NOT be served under /assets/
        self.active_path = os.path.join(self.assets_dir, "active.json")
        self.initial_active = {
            "id": "default",
            "name": "RECON01",
            "portrait": "/assets/operator_hud.png",
            "video": "/assets/operator_splash.mp4",
            "source": "local",
        }
        with open(self.active_path, "w", encoding="utf-8") as fh:
            json.dump(self.initial_active, fh)

        with open(os.path.join(self.assets_dir, "secret.txt"), "w", encoding="utf-8") as fh:
            fh.write("top-secret")

        nested_dir = os.path.join(self.assets_dir, "nested")
        os.makedirs(nested_dir, exist_ok=True)
        with open(os.path.join(nested_dir, "operator_hud.png"), "wb") as fh:
            fh.write(self.png_data)

        outside_file = os.path.join(self.tmpdir, "outside.png")
        with open(outside_file, "wb") as fh:
            fh.write(self.png_data)
        os.symlink(outside_file, os.path.join(self.assets_dir, "escape.png"))

        self.token = "test-assets-token-0123456789abcdef"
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

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, dict):
                data = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            else:
                data = body
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

    def _auth_headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.base_url,
        }

    # --- RFC 7233 Range & Caching Tests ---

    def test_suffix_range_returns_last_n_bytes(self):
        status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": "bytes=-500"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), "bytes 500-999/1000")
        self.assertEqual(hdrs.get("content-length"), "500")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertTrue(hdrs.get("etag"))
        self.assertEqual(body, self.mp4_data[500:])

    def test_suffix_range_larger_than_file_returns_full_range(self):
        status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": "bytes=-2000"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), "bytes 0-999/1000")
        self.assertEqual(hdrs.get("content-length"), "1000")
        self.assertEqual(body, self.mp4_data)

    def test_open_ended_and_closed_ranges(self):
        status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": "bytes=600-"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), "bytes 600-999/1000")
        self.assertEqual(body, self.mp4_data[600:])

        status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": "bytes=10-29"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), "bytes 10-29/1000")
        self.assertEqual(hdrs.get("content-length"), "20")
        self.assertEqual(body, self.mp4_data[10:30])

    def test_unsatisfiable_ranges_return_416(self):
        for rng in ("bytes=9999-", "bytes=1000-", "bytes=500-100", "bytes=-0"):
            status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": rng})
            self.assertEqual(status, 416, f"Expected 416 for {rng}")
            self.assertEqual(hdrs.get("content-range"), "bytes */1000")
            self.assertEqual(hdrs.get("content-length"), "0")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(body, b"")

    def test_zero_byte_file_full_and_range_requests(self):
        status, body, hdrs = self._request("GET", "/assets/empty.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-length"), "0")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertTrue(hdrs.get("etag"))
        self.assertEqual(body, b"")

        for rng in ("bytes=0-", "bytes=0-0", "bytes=-1"):
            status, body, hdrs = self._request("GET", "/assets/empty.mp4", headers={"Range": rng})
            self.assertEqual(status, 416, f"Expected 416 on empty file for {rng}")
            self.assertEqual(hdrs.get("content-range"), "bytes */0")
            self.assertEqual(hdrs.get("content-length"), "0")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(body, b"")

    def test_malformed_and_multirange_headers_fallback_to_200(self):
        for rng in ("bytes=0-10,20-30", "bytes=abc-def", "bytes=-", "items=0-10"):
            status, body, hdrs = self._request("GET", "/assets/operator_splash.mp4", headers={"Range": rng})
            self.assertEqual(status, 200, f"Expected 200 fallback for {rng}")
            self.assertEqual(hdrs.get("content-length"), "1000")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(body, self.mp4_data)

    def test_etag_and_if_none_match_304(self):
        status, body, hdrs = self._request("GET", "/assets/operator_hud.png")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.png_data)
        etag = hdrs.get("etag")
        self.assertTrue(etag and etag.startswith('"') and etag.endswith('"'))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        # Exact match -> 304
        status, body, hdrs = self._request("GET", "/assets/operator_hud.png", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(hdrs.get("etag"), etag)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        # Weak ETag match -> 304
        status, body, hdrs = self._request("GET", "/assets/operator_hud.png", headers={"If-None-Match": f"W/{etag}"})
        self.assertEqual(status, 304)

        # Non-matching ETag -> 200
        status, body, hdrs = self._request("GET", "/assets/operator_hud.png", headers={"If-None-Match": '"stale-etag"'})
        self.assertEqual(status, 200)
        self.assertEqual(body, self.png_data)

    # --- Media Allowlist & Traversal Tests ---

    def test_assets_media_allowlist_and_query_string(self):
        for path, ctype in (
            ("/assets/operator_splash.mp4?v=mindelta1", "video/mp4"),
            ("/assets/operator_hud.png", "image/png"),
            ("/assets/operator_rig.jpg", "image/jpeg"),
            ("/assets/operator_alt.webp", "image/webp"),
        ):
            status, _, hdrs = self._request("GET", path)
            self.assertEqual(status, 200, f"Expected 200 for {path}")
            self.assertEqual(hdrs.get("content-type"), ctype)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

    def test_assets_blocks_active_json_non_media_nested_and_traversal(self):
        blocked_paths = [
            "/assets/active.json",
            "/assets/secret.txt",
            "/assets/nested/operator_hud.png",
            "/assets/../deck_token",
            "/assets/%2e%2e/deck_token",
            "/assets/..%2fdeck_token",
            "/assets/escape.png",
            "/assets/",
        ]
        for path in blocked_paths:
            status, _, hdrs = self._request("GET", path)
            self.assertEqual(status, 404, f"Expected 404 for {path}, got {status}")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

    # --- Operator Selection Validation & Atomic Write Tests ---

    def test_operator_select_rejects_external_missing_and_invalid_urls(self):
        invalid_payloads = [
            {"portrait": "https://evil.example/p.png", "video": ""},
            {"portrait": "/assets/does_not_exist.png", "video": ""},
            {"portrait": "/assets/operator_splash.mp4", "video": ""},
            {"portrait": "/assets/active.json", "video": ""},
            {"portrait": "/assets/escape.png", "video": ""},
            {"portrait": "/assets/nested/operator_hud.png", "video": ""},
            {"portrait": "", "video": ""},
            {"portrait": "/assets/operator_hud.png", "video": "https://evil.example/v.mp4"},
            {"portrait": "/assets/operator_hud.png", "video": "/assets/missing.mp4"},
            {"portrait": "/assets/operator_hud.png", "video": "/assets/operator_hud.png"},
            {"portrait": "/assets/operator_hud.png", "video": 123},
        ]
        for payload in invalid_payloads:
            status, body, _ = self._request(
                "POST", "/api/operator/select", body=payload, headers=self._auth_headers()
            )
            self.assertEqual(status, 400, f"Expected 400 for {payload!r}, got {status}: {body}")
            data = json.loads(body.decode("utf-8"))
            self.assertFalse(data.get("ok"))

        # Verify active.json was not modified by any rejected request
        with open(self.active_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), self.initial_active)

    def test_operator_select_accepts_empty_video_and_valid_mp4(self):
        # Empty video (image-only operator)
        status, body, _ = self._request(
            "POST",
            "/api/operator/select",
            body={"name": "RECON02", "portrait": "/assets/operator_rig.jpg", "video": "", "source": "local"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        res = json.loads(body.decode("utf-8"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["active"]["portrait"], "/assets/operator_rig.jpg")
        self.assertEqual(res["active"]["video"], "")
        self.assertEqual(res["active"]["name"], "RECON02")

        # Valid MP4 video
        status, body, _ = self._request(
            "POST",
            "/api/operator/select",
            body={
                "name": "RECON03",
                "portrait": "/assets/operator_hud.png",
                "video": "/assets/operator_splash.mp4",
                "source": "local",
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        res = json.loads(body.decode("utf-8"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["active"]["video"], "/assets/operator_splash.mp4")

        with open(self.active_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["name"], "RECON03")
        self.assertEqual(saved["video"], "/assets/operator_splash.mp4")

    def test_atomic_active_json_write_uses_fsync_and_replace(self):
        with mock.patch("os.fsync", wraps=os.fsync) as mock_fsync, mock.patch(
            "os.replace", wraps=os.replace
        ) as mock_replace:
            status, body, _ = self._request(
                "POST",
                "/api/operator/select",
                body={"name": "ATOMIC01", "portrait": "/assets/operator_hud.png", "video": ""},
                headers=self._auth_headers(),
            )
            self.assertEqual(status, 200, body)
            self.assertTrue(mock_fsync.called, "Expected os.fsync to be called")
            self.assertTrue(mock_replace.called, "Expected os.replace to be called")
            src, dst = mock_replace.call_args[0]
            self.assertEqual(os.path.dirname(src), self.assets_dir)
            self.assertEqual(dst, self.active_path)

        # Ensure no leftover .tmp files remain in assets dir
        leftover = [fn for fn in os.listdir(self.assets_dir) if fn.endswith(".tmp")]
        self.assertEqual(leftover, [])

    def test_op_generate_uses_atomic_active_json_write(self):
        fake_b64 = base64.b64encode(self.png_data).decode("ascii")
        fake_resp_body = json.dumps({"data": [{"b64_json": fake_b64}]}).encode("utf-8")

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return fake_resp_body

        handler = object.__new__(deck_server.H)
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()), mock.patch(
            "os.fsync", wraps=os.fsync
        ) as mock_fsync, mock.patch("os.replace", wraps=os.replace) as mock_replace:
            res = handler._op_generate({"prompt": "cyberpunk scout", "api_key": "test-key", "save_key": False, "name": "GROK01"})

        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["active"]["name"], "GROK01")
        self.assertTrue(mock_fsync.called)
        self.assertTrue(mock_replace.called)
        with open(self.active_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["name"], "GROK01")


if __name__ == "__main__":
    unittest.main()
