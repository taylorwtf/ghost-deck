#!/usr/bin/env python3
"""Regression tests for confined file opening and streaming across /ring/, /assets/, /fonts/, and /api/exportfile."""

import errno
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


class TestConfinedFileRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_confined_test_")
        self.deck_dir = os.path.join(self.tmpdir, "deck")
        self.assets_dir = os.path.join(self.deck_dir, "assets")
        self.fonts_dir = os.path.join(self.deck_dir, "fonts")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.export_bundle = os.path.join(self.export_dir, "20261217_120000")
        self.outside_dir = os.path.join(self.tmpdir, "outside")

        for d in (
            self.assets_dir,
            self.fonts_dir,
            self.ring_dir,
            self.usb_ring_dir,
            self.export_bundle,
            self.outside_dir,
        ):
            os.makedirs(d, exist_ok=True)

        # Outside canary file
        self.canary_bytes = b"CANARY-SECRET-OUTSIDE-ROOT-9876543210\n"
        self.canary_path = os.path.join(self.outside_dir, "canary.txt")
        with open(self.canary_path, "wb") as fh:
            fh.write(self.canary_bytes)
        self.outside_csv = os.path.join(self.outside_dir, "wifi.csv")
        with open(self.outside_csv, "wb") as fh:
            fh.write(self.canary_bytes)

        # Valid files in each allowed root
        self.ring_pcap_bytes = b"PCAP-HEADER-" + os.urandom(deck_server.VAULT_VERIFY_CHUNK_SIZE * 2 + 123)
        with open(os.path.join(self.ring_dir, "cap_001.pcap"), "wb") as fh:
            fh.write(self.ring_pcap_bytes)
        self.ring_dlf_bytes = b"DLF-PAYLOAD-001"
        with open(os.path.join(self.ring_dir, "seg_001.dlf"), "wb") as fh:
            fh.write(self.ring_dlf_bytes)
        self.usb_dlf_bytes = b"USB-DLF-PAYLOAD-002"
        with open(os.path.join(self.usb_ring_dir, "usb_001.dlf"), "wb") as fh:
            fh.write(self.usb_dlf_bytes)
        with open(os.path.join(self.ring_dir, "notes.txt"), "wb") as fh:
            fh.write(b"private ring notes")

        self.asset_png_bytes = b"\x89PNG\r\n\x1a\n" + os.urandom(deck_server.VAULT_VERIFY_CHUNK_SIZE * 2 + 77)
        with open(os.path.join(self.assets_dir, "operator_hud.png"), "wb") as fh:
            fh.write(self.asset_png_bytes)
        self.asset_mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"M" * 4096
        with open(os.path.join(self.assets_dir, "operator_splash.mp4"), "wb") as fh:
            fh.write(self.asset_mp4_bytes)
        self.secret_prompt = "CONFIDENTIAL-OPERATOR-PROMPT-XYZ"
        with open(os.path.join(self.assets_dir, "active.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "id": "grok_1",
                    "name": "SPECTRE",
                    "video": "",
                    "portrait": "/assets/operator_hud.png",
                    "source": "grok",
                    "prompt": self.secret_prompt,
                },
                fh,
            )
        with open(os.path.join(self.assets_dir, "roster.json"), "w", encoding="utf-8") as fh:
            json.dump({"/assets/operator_hud.png": {"name": "SPECTRE", "prompt": self.secret_prompt}}, fh)

        self.font_woff2_bytes = b"wOF2" + os.urandom(deck_server.VAULT_VERIFY_CHUNK_SIZE + 512)
        with open(os.path.join(self.fonts_dir, "TestFont.woff2"), "wb") as fh:
            fh.write(self.font_woff2_bytes)
        with open(os.path.join(self.fonts_dir, "readme.txt"), "wb") as fh:
            fh.write(b"not a woff2 font")

        self.export_csv_bytes = b"bssid,ssid\n" + (b"aa:bb:cc:dd:ee:ff,ghost-net\n" * 3000)
        with open(os.path.join(self.export_bundle, "wifi.csv"), "wb") as fh:
            fh.write(self.export_csv_bytes)

        # Outside symlinks
        os.symlink(self.canary_path, os.path.join(self.ring_dir, "escape.pcap"))
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, "escape_usb.dlf"))
        os.symlink(self.canary_path, os.path.join(self.assets_dir, "escape.png"))
        os.symlink(self.canary_path, os.path.join(self.fonts_dir, "escape.woff2"))
        os.symlink(self.canary_path, os.path.join(self.export_bundle, "escape_file.csv"))
        os.symlink(self.outside_dir, os.path.join(self.export_dir, "20261217_linkdir"))

        # Inside symlinks
        os.symlink(os.path.join(self.ring_dir, "seg_001.dlf"), os.path.join(self.ring_dir, "inside.dlf"))
        os.symlink(os.path.join(self.assets_dir, "operator_hud.png"), os.path.join(self.assets_dir, "inside.png"))
        os.symlink(os.path.join(self.fonts_dir, "TestFont.woff2"), os.path.join(self.fonts_dir, "inside.woff2"))
        os.symlink(os.path.join(self.export_bundle, "wifi.csv"), os.path.join(self.export_bundle, "inside.csv"))
        os.symlink(self.export_bundle, os.path.join(self.export_dir, "20261217_insidedir"))

        # Directories disguised with valid extensions
        os.makedirs(os.path.join(self.ring_dir, "dir_as_file.pcap"), exist_ok=True)
        os.makedirs(os.path.join(self.assets_dir, "dir_as_file.png"), exist_ok=True)
        os.makedirs(os.path.join(self.fonts_dir, "dir_as_file.woff2"), exist_ok=True)
        os.makedirs(os.path.join(self.export_bundle, "dir_as_file.csv"), exist_ok=True)

        # Special files (FIFOs) disguised with valid extensions
        self.has_mkfifo = hasattr(os, "mkfifo")
        if self.has_mkfifo:
            os.mkfifo(os.path.join(self.ring_dir, "pipe.pcap"))
            os.mkfifo(os.path.join(self.assets_dir, "pipe.png"))
            os.mkfifo(os.path.join(self.fonts_dir, "pipe.woff2"))
            os.mkfifo(os.path.join(self.export_bundle, "pipe.csv"))

        self.token = "confined-routes-test-token-0123456789abcdef"
        self._orig = {
            "DECK_DIR": deck_server.DECK_DIR,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "RING_FILE_MAX_BYTES": deck_server.RING_FILE_MAX_BYTES,
            "ASSET_FILE_MAX_BYTES": deck_server.ASSET_FILE_MAX_BYTES,
            "FONT_FILE_MAX_BYTES": deck_server.FONT_FILE_MAX_BYTES,
            "EXPORT_FILE_MAX_BYTES": deck_server.EXPORT_FILE_MAX_BYTES,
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
        hdrs = dict(headers or {})
        if auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

    def test_valid_files_stream_across_all_four_routes(self):
        # /ring/ local .pcap (>2 chunks), .dlf, and usb__ .dlf
        code, body, hdrs = self._get("/ring/cap_001.pcap")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "application/octet-stream")
        self.assertEqual(body, self.ring_pcap_bytes)

        code, body, _ = self._get("/ring/seg_001.dlf")
        self.assertEqual(code, 200)
        self.assertEqual(body, self.ring_dlf_bytes)

        code, body, _ = self._get("/ring/usb__usb_001.dlf")
        self.assertEqual(code, 200)
        self.assertEqual(body, self.usb_dlf_bytes)

        # /assets/ unauthenticated full download, 206 range, and 304 ETag
        code, body, hdrs = self._get("/assets/operator_hud.png", auth=False)
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(body, self.asset_png_bytes)

        code_304, body_304, _ = self._get(
            "/assets/operator_hud.png",
            auth=False,
            headers={"If-None-Match": hdrs["etag"]},
        )
        self.assertEqual(code_304, 304)
        self.assertEqual(body_304, b"")

        code_206, body_206, hdrs_206 = self._get(
            "/assets/operator_splash.mp4",
            auth=False,
            headers={"Range": "bytes=0-127"},
        )
        self.assertEqual(code_206, 206)
        self.assertEqual(hdrs_206.get("content-type"), "video/mp4")
        self.assertEqual(body_206, self.asset_mp4_bytes[:128])

        # /fonts/ unauthenticated .woff2 (>1 chunk)
        code, body, hdrs = self._get("/fonts/TestFont.woff2", auth=False)
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "font/woff2")
        self.assertIn("immutable", hdrs.get("cache-control", ""))
        self.assertEqual(body, self.font_woff2_bytes)

        # /api/exportfile authenticated .csv (>1 chunk)
        code, body, hdrs = self._get("/api/exportfile?dir=20261217_120000&table=wifi")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "text/csv; charset=utf-8")
        self.assertEqual(body, self.export_csv_bytes)

    def test_rejects_outside_and_inside_symlinks_across_all_four_routes(self):
        cases = [
            ("/ring/escape.pcap", True),
            ("/ring/inside.dlf", True),
            ("/ring/usb__escape_usb.dlf", True),
            ("/assets/escape.png", False),
            ("/assets/inside.png", False),
            ("/fonts/escape.woff2", False),
            ("/fonts/inside.woff2", False),
            ("/api/exportfile?dir=20261217_120000&table=escape_file", True),
            ("/api/exportfile?dir=20261217_120000&table=inside", True),
            ("/api/exportfile?dir=20261217_linkdir&table=wifi", True),
            ("/api/exportfile?dir=20261217_insidedir&table=wifi", True),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                code, body, _ = self._get(path, auth=auth)
                self.assertIn(code, (400, 404), f"Expected 400/404 for symlink {path}, got {code}")
                self.assertNotIn(self.canary_bytes, body)
                self.assertNotIn(self.tmpdir.encode("utf-8"), body)

    def test_rejects_directories_and_special_files_across_all_four_routes(self):
        cases = [
            ("/ring/dir_as_file.pcap", True),
            ("/assets/dir_as_file.png", False),
            ("/fonts/dir_as_file.woff2", False),
            ("/api/exportfile?dir=20261217_120000&table=dir_as_file", True),
        ]
        if self.has_mkfifo:
            cases.extend(
                [
                    ("/ring/pipe.pcap", True),
                    ("/assets/pipe.png", False),
                    ("/fonts/pipe.woff2", False),
                    ("/api/exportfile?dir=20261217_120000&table=pipe", True),
                ]
            )
        for path, auth in cases:
            with self.subTest(path=path):
                code, body, _ = self._get(path, auth=auth)
                self.assertIn(code, (400, 404), f"Expected 400/404 for non-regular {path}, got {code}")
                self.assertNotIn(self.tmpdir.encode("utf-8"), body)

    def test_blocks_active_json_and_roster_json_while_preserving_operator_list(self):
        for path in ("/assets/active.json", "/assets/roster.json"):
            for auth in (False, True):
                with self.subTest(path=path, auth=auth):
                    code, body, _ = self._get(path, auth=auth)
                    self.assertEqual(code, 404)
                    self.assertNotIn(self.secret_prompt.encode("utf-8"), body)

        # Authenticated /api/operator/list continues to serve active operator metadata
        code, body, _ = self._get("/api/operator/list", auth=True)
        self.assertEqual(code, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["active"]["name"], "SPECTRE")
        self.assertEqual(payload["active"]["portrait"], "/assets/operator_hud.png")

    def test_enforces_extension_allowlists_on_ring_fonts_and_assets(self):
        disallowed = [
            ("/ring/notes.txt", True),
            ("/ring/usb__", True),
            ("/ring/usb__../canary.txt", True),
            ("/ring/sub/cap_001.pcap", True),
            ("/fonts/readme.txt", False),
            ("/fonts/sub/TestFont.woff2", False),
            ("/assets/sub/operator_hud.png", False),
        ]
        for path, auth in disallowed:
            with self.subTest(path=path):
                code, body, _ = self._get(path, auth=auth)
                self.assertEqual(code, 404, f"Expected 404 for {path}, got {code}")
                self.assertNotIn(b"private ring notes", body)
                self.assertNotIn(b"not a woff2 font", body)

    def test_returns_413_when_file_exceeds_route_size_cap(self):
        deck_server.RING_FILE_MAX_BYTES = 1024
        deck_server.ASSET_FILE_MAX_BYTES = 1024
        deck_server.FONT_FILE_MAX_BYTES = 1024
        deck_server.EXPORT_FILE_MAX_BYTES = 1024

        cases = [
            ("/ring/cap_001.pcap", True),
            ("/assets/operator_hud.png", False),
            ("/fonts/TestFont.woff2", False),
            ("/api/exportfile?dir=20261217_120000&table=wifi", True),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                code, body, _ = self._get(path, auth=auth)
                self.assertEqual(code, 413, f"Expected 413 for oversized {path}, got {code}")
                self.assertNotIn(self.tmpdir.encode("utf-8"), body)

    def test_error_responses_do_not_leak_paths_errno_or_tracebacks(self):
        with mock.patch("deck_server.os.open", side_effect=OSError(errno.EACCES, "Permission denied", self.canary_path)):
            for path, auth in (
                ("/ring/seg_001.dlf", True),
                ("/assets/operator_hud.png", False),
                ("/fonts/TestFont.woff2", False),
                ("/api/exportfile?dir=20261217_120000&table=wifi", True),
            ):
                with self.subTest(path=path):
                    code, body, _ = self._get(path, auth=auth)
                    self.assertEqual(code, 404)
                    self.assertNotIn(b"Permission denied", body)
                    self.assertNotIn(b"Traceback", body)
                    self.assertNotIn(self.tmpdir.encode("utf-8"), body)

    def test_open_confined_file_handles_eloop_race_and_streams_in_64k_chunks(self):
        with mock.patch("deck_server.os.open", side_effect=OSError(errno.ELOOP, "Too many symbolic links")):
            fd, st, err = deck_server._open_confined_file(
                self.ring_dir,
                ("seg_001.dlf",),
                allowed_exts=deck_server.CAPTURE_EXTS,
                max_bytes=deck_server.RING_FILE_MAX_BYTES,
            )
            self.assertIsNone(fd)
            self.assertIsNone(st)
            self.assertEqual(err, "invalid_path")

        # Verify _stream_open_file writes in <= 64 KiB chunks for a multi-chunk file
        fd, st, err = deck_server._open_confined_file(
            self.ring_dir,
            ("cap_001.pcap",),
            allowed_exts=deck_server.CAPTURE_EXTS,
            max_bytes=deck_server.RING_FILE_MAX_BYTES,
        )
        self.assertIsNone(err)
        handler = deck_server.H.__new__(deck_server.H)
        handler.headers = {}
        handler.close_connection = False
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        written_chunks = []
        handler.wfile = mock.Mock()
        handler.wfile.write.side_effect = lambda data: written_chunks.append(bytes(data))

        handler._stream_open_file(fd, st, "application/octet-stream")
        self.assertGreaterEqual(len(written_chunks), 3)
        self.assertTrue(all(len(c) <= deck_server.VAULT_VERIFY_CHUNK_SIZE for c in written_chunks))
        self.assertEqual(b"".join(written_chunks), self.ring_pcap_bytes)


if __name__ == "__main__":
    unittest.main()
