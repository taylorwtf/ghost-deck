#!/usr/bin/env python3
"""Regression tests for confined file serving routes and private operator state migration."""

import json
import os
import shutil
import stat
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


class TestFileRouteConfinement(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_confine_")
        self.deck_dir = os.path.join(self.tmpdir, "deck")
        self.assets_dir = os.path.join(self.deck_dir, "assets")
        self.fonts_dir = os.path.join(self.deck_dir, "fonts")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "exports")
        for d in (
            self.assets_dir,
            self.fonts_dir,
            self.ring_dir,
            self.usb_ring_dir,
            self.export_dir,
        ):
            os.makedirs(d, exist_ok=True)

        # Outside canary file that no route may ever disclose
        self.canary_path = os.path.join(self.tmpdir, "canary.secret")
        self.canary_bytes = b"TOP-SECRET-CANARY-BYTES-DO-NOT-DISCLOSE"
        with open(self.canary_path, "wb") as fh:
            fh.write(self.canary_bytes)

        # Outside directory for symlinked intermediate dir tests
        self.outside_dir = os.path.join(self.tmpdir, "outside_dir")
        os.makedirs(self.outside_dir, exist_ok=True)
        with open(os.path.join(self.outside_dir, "wifi.csv"), "wb") as fh:
            fh.write(self.canary_bytes)
        with open(os.path.join(self.outside_dir, "pic.png"), "wb") as fh:
            fh.write(self.canary_bytes)

        # Multi-chunk (>64 KiB) valid fixtures for all four routes
        self.ring_payload = b"PCAP-HEADER-" + (b"R" * (140 * 1024))
        with open(os.path.join(self.ring_dir, "capture.pcap"), "wb") as fh:
            fh.write(self.ring_payload)
        self.usb_payload = b"DLF-HEADER-" + (b"U" * (70 * 1024))
        with open(os.path.join(self.usb_ring_dir, "usb_cap.dlf"), "wb") as fh:
            fh.write(self.usb_payload)
        with open(os.path.join(self.ring_dir, "notes.txt"), "wb") as fh:
            fh.write(b"non-capture text")

        self.asset_payload = b"\x89PNG\r\n\x1a\n" + (b"A" * (130 * 1024))
        with open(os.path.join(self.assets_dir, "operator_hud.png"), "wb") as fh:
            fh.write(self.asset_payload)
        with open(os.path.join(self.assets_dir, "operator_splash.mp4"), "wb") as fh:
            fh.write(b"\x00\x00\x00\x18ftypmp42" + b"M" * 4096)

        self.font_payload = b"wOF2" + (b"F" * (96 * 1024))
        with open(os.path.join(self.fonts_dir, "TestFont.woff2"), "wb") as fh:
            fh.write(self.font_payload)
        with open(os.path.join(self.fonts_dir, "notes.txt"), "wb") as fh:
            fh.write(b"not a font")

        self.export_bundle = os.path.join(self.export_dir, "bundle_01")
        os.makedirs(self.export_bundle, exist_ok=True)
        self.export_payload = b"col1,col2\n" + (b"a,b\n" * (20 * 1024))
        with open(os.path.join(self.export_bundle, "wifi.csv"), "wb") as fh:
            fh.write(self.export_payload)

        # Symlink escape fixtures across all four routes
        os.symlink(self.canary_path, os.path.join(self.ring_dir, "escape.pcap"))
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, "escape.dlf"))
        os.symlink(os.path.join(self.ring_dir, "capture.pcap"), os.path.join(self.ring_dir, "internal.pcap"))
        os.symlink(self.canary_path, os.path.join(self.assets_dir, "escape.png"))
        os.symlink(self.outside_dir, os.path.join(self.assets_dir, "linked_dir"))
        os.symlink(self.canary_path, os.path.join(self.fonts_dir, "escape.woff2"))
        os.symlink(self.canary_path, os.path.join(self.export_bundle, "escape.csv"))
        os.symlink(self.outside_dir, os.path.join(self.export_dir, "linked_bundle"))

        # Non-regular file fixtures (directory with allowed extension + FIFO)
        os.makedirs(os.path.join(self.ring_dir, "dir.pcap"), exist_ok=True)
        os.makedirs(os.path.join(self.assets_dir, "dir.png"), exist_ok=True)
        os.makedirs(os.path.join(self.fonts_dir, "dir.woff2"), exist_ok=True)
        os.makedirs(os.path.join(self.export_bundle, "dir.csv"), exist_ok=True)
        if hasattr(os, "mkfifo"):
            os.mkfifo(os.path.join(self.ring_dir, "pipe.pcap"))
            os.mkfifo(os.path.join(self.assets_dir, "pipe.png"))
            os.mkfifo(os.path.join(self.fonts_dir, "pipe.woff2"))
            os.mkfifo(os.path.join(self.export_bundle, "pipe.csv"))

        self.token = "confine-test-token-0123456789abcdef"
        self._orig = {
            "DECK_DIR": deck_server.DECK_DIR,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
        }
        deck_server.DECK_DIR = self.deck_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, auth=True, headers=None):
        hdrs = {}
        if auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def test_valid_chunked_streaming_across_all_four_routes(self):
        st, body, hdrs = self._get("/ring/capture.pcap")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "application/octet-stream")
        self.assertEqual(body, self.ring_payload)

        st, body, _ = self._get("/ring/usb__usb_cap.dlf")
        self.assertEqual(st, 200)
        self.assertEqual(body, self.usb_payload)

        st, body, hdrs = self._get("/assets/operator_hud.png", auth=False)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(body, self.asset_payload)

        st, body, hdrs = self._get("/fonts/TestFont.woff2", auth=False)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "font/woff2")
        self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400, immutable")
        self.assertEqual(body, self.font_payload)

        st, body, hdrs = self._get("/api/exportfile?dir=bundle_01&table=wifi")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "text/csv; charset=utf-8")
        self.assertEqual(body, self.export_payload)

    def test_symlink_escapes_and_internal_symlinks_rejected_on_all_routes(self):
        paths = [
            ("/ring/escape.pcap", True),
            ("/ring/usb__escape.dlf", True),
            ("/ring/internal.pcap", True),
            ("/assets/escape.png", False),
            ("/assets/linked_dir/pic.png", False),
            ("/fonts/escape.woff2", False),
            ("/api/exportfile?dir=bundle_01&table=escape", True),
            ("/api/exportfile?dir=linked_bundle&table=wifi", True),
        ]
        for path, auth in paths:
            with self.subTest(path=path):
                st, body, _ = self._get(path, auth=auth)
                self.assertIn(st, (400, 404), f"Expected 400/404 for {path}, got {st}")
                self.assertNotIn(self.canary_bytes, body)

    def test_non_regular_files_directories_and_fifos_rejected(self):
        paths = [
            ("/ring/dir.pcap", True),
            ("/assets/dir.png", False),
            ("/fonts/dir.woff2", False),
            ("/api/exportfile?dir=bundle_01&table=dir", True),
        ]
        if hasattr(os, "mkfifo"):
            paths.extend([
                ("/ring/pipe.pcap", True),
                ("/assets/pipe.png", False),
                ("/fonts/pipe.woff2", False),
                ("/api/exportfile?dir=bundle_01&table=pipe", True),
            ])
        for path, auth in paths:
            with self.subTest(path=path):
                st, _, _ = self._get(path, auth=auth)
                self.assertIn(st, (400, 404), f"Expected 400/404 for non-regular {path}, got {st}")

    def test_extension_allowlists_and_static_json_blocked(self):
        # Manually place stale JSON files in assets/
        with open(os.path.join(self.assets_dir, "active.json"), "w", encoding="utf-8") as fh:
            json.dump({"prompt": "secret operator prompt"}, fh)
        with open(os.path.join(self.assets_dir, "roster.json"), "w", encoding="utf-8") as fh:
            json.dump({"secret": "roster"}, fh)
        with open(os.path.join(self.assets_dir, "notes.txt"), "w", encoding="utf-8") as fh:
            fh.write("plain text")

        self.assertNotIn(".json", deck_server._STATIC_ASSET_MIME)

        for path, auth in (
            ("/assets/active.json", False),
            ("/assets/roster.json", False),
            ("/assets/notes.txt", False),
            ("/ring/notes.txt", True),
            ("/fonts/notes.txt", False),
        ):
            with self.subTest(path=path):
                st, body, _ = self._get(path, auth=auth)
                self.assertEqual(st, 404, f"Expected 404 for disallowed extension {path}, got {st}")
                self.assertNotIn(b"secret operator prompt", body)

    def test_traversal_and_nested_segments_rejected(self):
        for path, auth in (
            ("/ring/sub/capture.pcap", True),
            ("/ring/usb__", True),
            ("/fonts/sub/TestFont.woff2", False),
            ("/assets/", False),
            ("/ring/", True),
            ("/fonts/", False),
        ):
            with self.subTest(path=path):
                st, _, _ = self._get(path, auth=auth)
                self.assertIn(st, (400, 404), f"Expected 400/404 for {path}, got {st}")

    def test_oversized_files_return_413_across_all_four_routes(self):
        with (
            mock.patch.object(deck_server, "RING_FILE_MAX_BYTES", 1024),
            mock.patch.object(deck_server, "ASSET_FILE_MAX_BYTES", 1024),
            mock.patch.object(deck_server, "FONT_FILE_MAX_BYTES", 1024),
            mock.patch.object(deck_server, "EXPORT_FILE_MAX_BYTES", 1024),
        ):
            for path, auth in (
                ("/ring/capture.pcap", True),
                ("/ring/usb__usb_cap.dlf", True),
                ("/assets/operator_hud.png", False),
                ("/fonts/TestFont.woff2", False),
                ("/api/exportfile?dir=bundle_01&table=wifi", True),
            ):
                with self.subTest(path=path):
                    st, _, _ = self._get(path, auth=auth)
                    self.assertEqual(st, 413, f"Expected 413 for oversized {path}, got {st}")

    def test_legacy_operator_active_migration_and_failure_safety(self):
        legacy_ap = os.path.join(self.assets_dir, "active.json")
        private_ap = os.path.join(self.deck_dir, "operator_active.json")
        legacy_data = {
            "id": "legacy_op",
            "name": "GHOST-MIGRATED",
            "portrait": "/assets/operator_hud.png",
            "video": "/assets/operator_splash.mp4",
            "source": "grok",
            "prompt": "tactical neon operator prompt",
        }
        with open(legacy_ap, "w", encoding="utf-8") as fh:
            json.dump(legacy_data, fh)

        # If atomic write fails during migration, legacy active.json MUST NOT be deleted
        with mock.patch.object(deck_server, "_write_json_private_atomic", side_effect=OSError("disk full")):
            st, body, _ = self._get("/api/operator/list")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body.decode("utf-8"))["active"]["name"], "GHOST-MIGRATED")
        self.assertTrue(os.path.exists(legacy_ap), "Legacy active.json must survive failed migration write")
        self.assertFalse(os.path.exists(private_ap))

        # On next read without write error, legacy active.json migrates to private 0o600 path and is deleted
        st, body, _ = self._get("/api/operator/list")
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["active"]["name"], "GHOST-MIGRATED")
        self.assertEqual(data["active"]["prompt"], "tactical neon operator prompt")
        self.assertTrue(os.path.isfile(private_ap))
        self.assertEqual(stat.S_IMODE(os.stat(private_ap).st_mode), 0o600)
        self.assertFalse(os.path.exists(legacy_ap))

        # GET /assets/active.json returns 404
        st_asset, _, _ = self._get("/assets/active.json", auth=False)
        self.assertEqual(st_asset, 404)


if __name__ == "__main__":
    unittest.main()
