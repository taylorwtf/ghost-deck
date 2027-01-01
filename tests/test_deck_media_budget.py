#!/usr/bin/env python3
"""Tests for deck/assets/ media budget, asset integrity, and static range serving."""

import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
ASSETS_DIR = os.path.join(DECK_DIR, "assets")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

ASSET_BUDGET_BYTES = 600 * 1024  # 600 KiB strict cap


def _mp4_top_level_boxes(path):
    boxes = []
    with open(path, "rb") as fh:
        data = fh.read()
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        if size == 0:
            boxes.append(kind.decode("latin1"))
            break
        if size == 1 and pos + 16 <= len(data):
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
        if size < 8:
            break
        boxes.append(kind.decode("latin1"))
        pos += size
    return boxes


class TestDeckMediaBudget(unittest.TestCase):
    def test_assets_total_size_under_budget(self):
        self.assertTrue(os.path.isdir(ASSETS_DIR), "deck/assets directory must exist")
        total = 0
        files = []
        for root, _, names in os.walk(ASSETS_DIR):
            for name in names:
                fp = os.path.join(root, name)
                sz = os.path.getsize(fp)
                total += sz
                files.append((name, sz))
        self.assertGreater(len(files), 0, "deck/assets must not be empty")
        self.assertLessEqual(
            total,
            ASSET_BUDGET_BYTES,
            f"deck/assets/ total size {total} bytes exceeds budget {ASSET_BUDGET_BYTES} bytes: {files}",
        )

    def test_referenced_default_assets_exist(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        html_refs = set(re.findall(r'/assets/([A-Za-z0-9._-]+)', html))
        self.assertIn("operator_splash.mp4", html_refs)
        self.assertIn("operator_rig.webp", html_refs)
        self.assertNotIn("operator_rig.png", html_refs)
        for name in html_refs:
            self.assertTrue(
                os.path.isfile(os.path.join(ASSETS_DIR, name)),
                f"Asset referenced in deck/index.html is missing: {name}",
            )

        with open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8") as fh:
            server_src = fh.read()
        self.assertIn("'/assets/operator_splash.mp4'", server_src)
        self.assertIn("'/assets/operator_hud.webp'", server_src)
        self.assertTrue(os.path.isfile(os.path.join(ASSETS_DIR, "operator_hud.webp")))

    def test_splash_video_has_faststart_moov_before_mdat(self):
        mp4_path = os.path.join(ASSETS_DIR, "operator_splash.mp4")
        boxes = _mp4_top_level_boxes(mp4_path)
        self.assertIn("moov", boxes)
        self.assertIn("mdat", boxes)
        self.assertLess(
            boxes.index("moov"),
            boxes.index("mdat"),
            f"Expected moov atom before mdat for faststart, got box order: {boxes}",
        )


class TestDeckAssetServingAndOperatorFallback(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_media_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        shutil.copytree(ASSETS_DIR, self.assets_dir)
        with open(os.path.join(self.assets_dir, "sample.webm"), "wb") as fh:
            fh.write(b"\x1a\x45\xdf\xa3" + b"WEBM_TEST_PAYLOAD" * 8)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self.token = "media-test-token-0123456789abcdef"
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

    def _request(self, method, path, headers=None, auth=True):
        hdrs = {}
        if auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def _get(self, path, headers=None, auth=True):
        return self._request("GET", path, headers=headers, auth=auth)

    def _head(self, path, headers=None, auth=True):
        return self._request("HEAD", path, headers=headers, auth=auth)

    def test_send_file_range_mime_etag_cache_and_206(self):
        expected_types = {
            "/assets/operator_splash.mp4": "video/mp4",
            "/assets/operator_rig.webp": "image/webp",
            "/assets/operator_hud.webp": "image/webp",
            "/assets/sample.webm": "video/webm",
        }
        for path, mime in expected_types.items():
            status, body, hdrs = self._get(path)
            self.assertEqual(status, 200, f"GET {path} failed")
            self.assertEqual(hdrs.get("content-type"), mime)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400")
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertTrue(hdrs.get("etag"), f"Missing ETag on {path}")
            self.assertGreater(len(body), 0)

        # Conditional GET with matching ETag returns 304 Not Modified
        _, _, hdrs_full = self._get("/assets/operator_rig.webp")
        status_304, body_304, hdrs_304 = self._get(
            "/assets/operator_rig.webp",
            headers={"If-None-Match": hdrs_full["etag"]},
        )
        self.assertEqual(status_304, 304)
        self.assertEqual(body_304, b"")
        self.assertEqual(hdrs_304.get("etag"), hdrs_full["etag"])

        # Range request returns 206 Partial Content with accurate slice and headers
        mp4_path = os.path.join(self.assets_dir, "operator_splash.mp4")
        with open(mp4_path, "rb") as fh:
            mp4_bytes = fh.read()
        status_206, chunk, hdrs_206 = self._get(
            "/assets/operator_splash.mp4",
            headers={"Range": "bytes=0-1023"},
        )
        self.assertEqual(status_206, 206)
        self.assertEqual(hdrs_206.get("content-type"), "video/mp4")
        self.assertEqual(hdrs_206.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs_206.get("cache-control"), "public, max-age=86400")
        self.assertTrue(hdrs_206.get("etag"))
        self.assertEqual(hdrs_206.get("content-range"), f"bytes 0-1023/{len(mp4_bytes)}")
        self.assertEqual(chunk, mp4_bytes[:1024])

    def test_operator_defaults_and_legacy_active_json_fallback(self):
        # Default list without active.json
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["active"]["portrait"], "/assets/operator_hud.webp")
        self.assertEqual(data["active"]["video"], "/assets/operator_splash.mp4")
        by_portrait = {item["portrait"]: item for item in data["items"]}
        self.assertIn("/assets/operator_hud.webp", by_portrait)
        self.assertEqual(by_portrait["/assets/operator_hud.webp"]["video"], "/assets/operator_splash.mp4")

        # Legacy active.json pointing to removed operator_hud.png falls back to operator_hud.webp
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"id": "default", "name": "RECON01", "video": "/assets/operator_splash.mp4", "portrait": "/assets/operator_hud.png", "source": "local"},
                fh,
            )
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/operator_hud.webp")

        # Legacy active.json pointing to removed operator_rig.png falls back to operator_rig.webp
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "rig", "name": "RIG01", "video": "", "portrait": "/assets/operator_rig.png", "source": "local"}, fh)
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/operator_rig.webp")

        # Existing Grok-generated PNG portrait is preserved untouched
        grok_png = os.path.join(self.assets_dir, "grok_1700000000.png")
        with open(grok_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "grok_1700000000", "name": "GROK-0000", "video": "", "portrait": "/assets/grok_1700000000.png", "source": "grok"}, fh)
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/grok_1700000000.png")

    def test_send_file_range_rfc9110_suffix_unsatisfiable_invalid_and_weak_etag(self):
        mp4_path = os.path.join(self.assets_dir, "operator_splash.mp4")
        with open(mp4_path, "rb") as fh:
            mp4_bytes = fh.read()
        total = len(mp4_bytes)

        # Suffix range returns the last N bytes
        status, chunk, hdrs = self._get("/assets/operator_splash.mp4", headers={"Range": "bytes=-100"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), f"bytes {total - 100}-{total - 1}/{total}")
        self.assertEqual(hdrs.get("content-length"), "100")
        self.assertEqual(chunk, mp4_bytes[-100:])

        # Suffix range larger than file size clamps start to 0 and returns full file as 206
        status, chunk, hdrs = self._get("/assets/operator_splash.mp4", headers={"Range": f"bytes=-{total + 500}"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), f"bytes 0-{total - 1}/{total}")
        self.assertEqual(hdrs.get("content-length"), str(total))
        self.assertEqual(chunk, mp4_bytes)

        # Open-ended range from offset to EOF
        status, chunk, hdrs = self._get("/assets/operator_splash.mp4", headers={"Range": f"bytes={total - 64}-"})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get("content-range"), f"bytes {total - 64}-{total - 1}/{total}")
        self.assertEqual(chunk, mp4_bytes[-64:])

        # Unsatisfiable ranges: suffix 0, out-of-bounds start, and inverted range -> 416
        for bad_range in ("bytes=-0", f"bytes={total}-", "bytes=99999999-", "bytes=200-100"):
            status, body, hdrs = self._get("/assets/operator_splash.mp4", headers={"Range": bad_range})
            self.assertEqual(status, 416, f"Expected 416 for Range: {bad_range}, got {status}")
            self.assertEqual(hdrs.get("content-range"), f"bytes */{total}")
            self.assertEqual(hdrs.get("content-length"), "0")
            self.assertEqual(body, b"")

        # Zero-byte file with any valid Range header returns 416 with Content-Range: bytes */0
        empty_path = os.path.join(self.assets_dir, "empty.png")
        with open(empty_path, "wb"):
            pass
        for rng in ("bytes=0-0", "bytes=0-", "bytes=-10"):
            status, body, hdrs = self._get("/assets/empty.png", headers={"Range": rng})
            self.assertEqual(status, 416, f"Expected 416 for empty file Range: {rng}, got {status}")
            self.assertEqual(hdrs.get("content-range"), "bytes */0")
            self.assertEqual(body, b"")
        # Zero-byte file without Range returns 200 with empty body
        status, body, hdrs = self._get("/assets/empty.png")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-length"), "0")
        self.assertEqual(body, b"")

        # Syntactically invalid Range headers are ignored with full 200 response
        for invalid_range in ("bytes=abc-def", "bytes=-", "bytes=--10", "items=0-10"):
            status, body, hdrs = self._get("/assets/operator_splash.mp4", headers={"Range": invalid_range})
            self.assertEqual(status, 200, f"Expected 200 for invalid Range: {invalid_range}, got {status}")
            self.assertEqual(len(body), total)
            self.assertNotIn("content-range", hdrs)

        # Weak and multi-value If-None-Match handled via _etag_matches
        _, _, hdrs_full = self._get("/assets/operator_rig.webp")
        etag = hdrs_full["etag"]
        for inm in (f"W/{etag}", f'"other", {etag}', "*"):
            status, body, hdrs = self._get("/assets/operator_rig.webp", headers={"If-None-Match": inm})
            self.assertEqual(status, 304, f"Expected 304 for If-None-Match: {inm}")
            self.assertEqual(body, b"")
            self.assertEqual(hdrs.get("etag"), etag)

    def test_head_requests_on_assets_and_unsupported_paths(self):
        mp4_path = os.path.join(self.assets_dir, "operator_splash.mp4")
        total = os.path.getsize(mp4_path)

        # Authenticated HEAD /assets/operator_splash.mp4 returns 200 with headers and empty body
        status, body, hdrs = self._head("/assets/operator_splash.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(hdrs.get("content-type"), "video/mp4")
        self.assertEqual(hdrs.get("content-length"), str(total))
        self.assertEqual(hdrs.get("accept-ranges"), "bytes")
        self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400")
        self.assertTrue(hdrs.get("etag"))

        # Authenticated HEAD with Range returns 206 with Content-Range, Content-Length, empty body
        status, body, hdrs = self._head("/assets/operator_splash.mp4", headers={"Range": "bytes=-100"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"")
        self.assertEqual(hdrs.get("content-range"), f"bytes {total - 100}-{total - 1}/{total}")
        self.assertEqual(hdrs.get("content-length"), "100")

        # Unauthenticated HEAD on /assets/ returns 401 with empty body
        status, body, hdrs = self._head("/assets/operator_splash.mp4", auth=False)
        self.assertEqual(status, 401)
        self.assertEqual(body, b"")
        self.assertIn("Bearer", hdrs.get("www-authenticate", ""))

        # HEAD on unsupported non-asset path returns 405 with empty body
        status, body, hdrs = self._head("/api/version")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")

    def test_assets_require_auth_and_reject_non_media_dotfiles_nested_and_symlinks(self):
        # Populate active.json, roster.json, dotfiles, nested file, and escaping/internal symlinks
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "grok_1", "prompt": "secret prompt"}, fh)
        with open(os.path.join(self.assets_dir, "roster.json"), "w", encoding="utf-8") as fh:
            json.dump({"items": []}, fh)
        with open(os.path.join(self.assets_dir, ".active.123.tmp"), "w", encoding="utf-8") as fh:
            fh.write('{"prompt": "tmp secret"}')
        with open(os.path.join(self.assets_dir, ".hidden.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        nested_dir = os.path.join(self.assets_dir, "sub")
        os.makedirs(nested_dir, exist_ok=True)
        with open(os.path.join(nested_dir, "nested.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        outside_file = os.path.join(self.tmpdir, "outside.png")
        with open(outside_file, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nOUTSIDE")
        os.symlink(outside_file, os.path.join(self.assets_dir, "escape.png"))
        os.symlink(active_path, os.path.join(self.assets_dir, "leak.png"))

        # Unauthenticated GET to /assets/ returns 401
        for path in ("/assets/operator_splash.mp4", "/assets/active.json", "/assets/roster.json"):
            status, _, hdrs = self._get(path, auth=False)
            self.assertEqual(status, 401, f"Expected 401 for unauthenticated GET {path}, got {status}")
            self.assertIn("Bearer", hdrs.get("www-authenticate", ""))

        # Authenticated GET and HEAD reject non-media files, dotfiles, nested paths, and symlinks with 404
        blocked_paths = (
            "/assets/",
            "/assets/active.json",
            "/assets/roster.json",
            "/assets/.active.123.tmp",
            "/assets/.hidden.png",
            "/assets/sub/nested.png",
            "/assets/escape.png",
            "/assets/leak.png",
        )
        for path in blocked_paths:
            status_get, body_get, _ = self._get(path)
            self.assertEqual(status_get, 404, f"Expected 404 for GET {path}, got {status_get}")
            self.assertNotIn(b"secret prompt", body_get)
            self.assertNotIn(b"OUTSIDE", body_get)
            status_head, body_head, _ = self._head(path)
            self.assertEqual(status_head, 404, f"Expected 404 for HEAD {path}, got {status_head}")
            self.assertEqual(body_head, b"")


if __name__ == "__main__":
    unittest.main()
