#!/usr/bin/env python3
"""Regression tests for confined file opening, extension filtering, size caps, and chunked streaming."""

import http.client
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


class _ReadTrackingFile:
    """Wraps a file object to record read() chunk sizes without altering behavior."""

    def __init__(self, inner, read_sizes):
        self._inner = inner
        self._read_sizes = read_sizes

    def read(self, size=-1):
        self._read_sizes.append(size)
        return self._inner.read(size)

    def seek(self, *args, **kwargs):
        return self._inner.seek(*args, **kwargs)

    def close(self):
        return self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class TestFileRouteConfinement(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_confinement_")
        self.deck_dir = os.path.join(self.tmpdir, "deck")
        self.assets_dir = os.path.join(self.deck_dir, "assets")
        self.fonts_dir = os.path.join(self.deck_dir, "fonts")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.bundle_dir = os.path.join(self.export_dir, "20261220_120000")
        self.outside_dir = os.path.join(self.tmpdir, "outside_bundle")

        for d in (
            self.assets_dir,
            self.fonts_dir,
            self.ring_dir,
            self.usb_ring_dir,
            self.bundle_dir,
            self.outside_dir,
        ):
            os.makedirs(d, exist_ok=True)

        # Canary file outside every allowed root
        self.canary_bytes = b"SECRET-CANARY-DO-NOT-SERVE-998877\n"
        self.canary_path = os.path.join(self.tmpdir, "canary.dat")
        with open(self.canary_path, "wb") as fh:
            fh.write(self.canary_bytes)
        with open(os.path.join(self.outside_dir, "wifi.csv"), "wb") as fh:
            fh.write(self.canary_bytes)

        # Valid fixtures in each root
        self.pcap_bytes = b"VALID-PCAP-BYTES"
        self.dlf_bytes = b"VALID-DLF-BYTES"
        self.usb_dlf_bytes = b"VALID-USB-DLF-BYTES"
        with open(os.path.join(self.ring_dir, "cap_01.pcap"), "wb") as fh:
            fh.write(self.pcap_bytes)
        with open(os.path.join(self.ring_dir, "seg_01.dlf"), "wb") as fh:
            fh.write(self.dlf_bytes)
        with open(os.path.join(self.ring_dir, "notes.txt"), "wb") as fh:
            fh.write(b"non-capture-note")
        with open(os.path.join(self.usb_ring_dir, "usb_01.dlf"), "wb") as fh:
            fh.write(self.usb_dlf_bytes)

        self.png_bytes = b"\x89PNG\r\n\x1a\nPNGDATA"
        self.mp4_bytes = b"\x00\x00\x00\x18ftypmp42MP4DATA"
        with open(os.path.join(self.assets_dir, "operator_hud.webp"), "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")
        with open(os.path.join(self.assets_dir, "operator_splash.mp4"), "wb") as fh:
            fh.write(self.mp4_bytes)
        with open(os.path.join(self.assets_dir, "grok_1.png"), "wb") as fh:
            fh.write(self.png_bytes)
        with open(os.path.join(self.assets_dir, "secret.txt"), "wb") as fh:
            fh.write(b"not-an-asset")

        # active.json containing a saved operator prompt
        self.saved_prompt = "CONFIDENTIAL-OPERATOR-PROMPT-XYZ"
        self.active_payload = {
            "id": "grok_1",
            "name": "GHOST01",
            "portrait": "/assets/grok_1.png",
            "video": "",
            "source": "grok",
            "prompt": self.saved_prompt,
        }
        with open(os.path.join(self.assets_dir, "active.json"), "w", encoding="utf-8") as fh:
            json.dump(self.active_payload, fh)

        self.font_bytes = b"wOF2FONTBYTES"
        with open(os.path.join(self.fonts_dir, "JetBrainsMono-Regular.woff2"), "wb") as fh:
            fh.write(self.font_bytes)
        with open(os.path.join(self.fonts_dir, "notes.txt"), "wb") as fh:
            fh.write(b"font-readme")
        with open(os.path.join(self.fonts_dir, "legacy.ttf"), "wb") as fh:
            fh.write(b"TTFDATA")

        self.csv_bytes = b"bssid,ssid\naa:bb:cc:dd:ee:ff,ghost\n"
        with open(os.path.join(self.bundle_dir, "wifi.csv"), "wb") as fh:
            fh.write(self.csv_bytes)

        # Outside symlinks (with allowed extensions)
        os.symlink(self.canary_path, os.path.join(self.ring_dir, "escape.pcap"))
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, "escape_usb.dlf"))
        os.symlink(self.canary_path, os.path.join(self.assets_dir, "escape.png"))
        os.symlink(self.canary_path, os.path.join(self.fonts_dir, "escape.woff2"))
        os.symlink(self.canary_path, os.path.join(self.bundle_dir, "escape.csv"))
        os.symlink(self.outside_dir, os.path.join(self.export_dir, "escape_dir"))

        # Inside symlinks (pointing to valid files/dirs inside the same root)
        os.symlink(os.path.join(self.ring_dir, "cap_01.pcap"), os.path.join(self.ring_dir, "inside.pcap"))
        os.symlink(os.path.join(self.assets_dir, "grok_1.png"), os.path.join(self.assets_dir, "inside.png"))
        os.symlink(
            os.path.join(self.fonts_dir, "JetBrainsMono-Regular.woff2"),
            os.path.join(self.fonts_dir, "inside.woff2"),
        )
        os.symlink(os.path.join(self.bundle_dir, "wifi.csv"), os.path.join(self.bundle_dir, "inside.csv"))
        os.symlink(self.bundle_dir, os.path.join(self.export_dir, "inside_dir"))

        # Directories disguised with allowed extensions
        os.makedirs(os.path.join(self.ring_dir, "dir.pcap"), exist_ok=True)
        os.makedirs(os.path.join(self.assets_dir, "dir.png"), exist_ok=True)
        os.makedirs(os.path.join(self.fonts_dir, "dir.woff2"), exist_ok=True)
        os.makedirs(os.path.join(self.bundle_dir, "dir.csv"), exist_ok=True)

        # Special files (FIFOs) disguised with allowed extensions
        if hasattr(os, "mkfifo"):
            os.mkfifo(os.path.join(self.ring_dir, "fifo.pcap"))
            os.mkfifo(os.path.join(self.assets_dir, "fifo.png"))
            os.mkfifo(os.path.join(self.fonts_dir, "fifo.woff2"))
            os.mkfifo(os.path.join(self.bundle_dir, "fifo.csv"))

        self.token = "confinement-test-token-0123456789abcdef"
        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_ring_dir = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_ring_max = deck_server.RING_FILE_MAX_BYTES
        self._orig_asset_max = deck_server.ASSET_FILE_MAX_BYTES
        self._orig_font_max = deck_server.FONT_FILE_MAX_BYTES
        self._orig_export_max = deck_server.EXPORT_FILE_MAX_BYTES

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
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.RING_DIR = self._orig_ring_dir
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.RING_FILE_MAX_BYTES = self._orig_ring_max
        deck_server.ASSET_FILE_MAX_BYTES = self._orig_asset_max
        deck_server.FONT_FILE_MAX_BYTES = self._orig_font_max
        deck_server.EXPORT_FILE_MAX_BYTES = self._orig_export_max
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, auth=True, headers=None):
        hdrs = dict(headers or {})
        if auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def _raw_get(self, path, auth=True):
        """Send raw HTTP GET without client-side URL normalization (for /../ tests)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        try:
            conn.request("GET", path, headers=hdrs)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, body
        finally:
            conn.close()

    def _assert_no_leak(self, body):
        self.assertNotIn(self.canary_bytes, body)
        self.assertNotIn(self.tmpdir.encode("utf-8"), body)
        self.assertNotIn(b"Traceback", body)
        self.assertNotIn(b"ELOOP", body)
        self.assertNotIn(b"ENOENT", body)

    def test_valid_files_served_across_all_four_routes(self):
        status, body, hdrs = self._get("/ring/cap_01.pcap")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.pcap_bytes)
        self.assertEqual(hdrs.get("content-type"), "application/octet-stream")

        status, body, _ = self._get("/ring/seg_01.dlf")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.dlf_bytes)

        status, body, _ = self._get("/ring/usb__usb_01.dlf")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.usb_dlf_bytes)

        status, body, hdrs = self._get("/assets/grok_1.png", auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.png_bytes)
        self.assertEqual(hdrs.get("content-type"), "image/png")

        status, body, hdrs = self._get("/fonts/JetBrainsMono-Regular.woff2", auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.font_bytes)
        self.assertEqual(hdrs.get("content-type"), "font/woff2")
        self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400, immutable")

        status, body, hdrs = self._get("/api/exportfile?dir=20261220_120000&table=wifi")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.csv_bytes)
        self.assertEqual(hdrs.get("content-type"), "text/csv; charset=utf-8")

    def test_rejects_outside_and_inside_symlinks_on_all_four_routes(self):
        cases = [
            ("/ring/escape.pcap", True),
            ("/ring/usb__escape_usb.dlf", True),
            ("/ring/inside.pcap", True),
            ("/assets/escape.png", False),
            ("/assets/inside.png", False),
            ("/fonts/escape.woff2", False),
            ("/fonts/inside.woff2", False),
            ("/api/exportfile?dir=20261220_120000&table=escape", True),
            ("/api/exportfile?dir=20261220_120000&table=inside", True),
            ("/api/exportfile?dir=escape_dir&table=wifi", True),
            ("/api/exportfile?dir=inside_dir&table=wifi", True),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                status, body, _ = self._get(path, auth=auth)
                self.assertIn(status, (400, 404), f"Expected 400/404 for {path}, got {status}")
                self._assert_no_leak(body)

    def test_rejects_directories_and_fifos_without_blocking(self):
        cases = [
            ("/ring/dir.pcap", True),
            ("/assets/dir.png", False),
            ("/fonts/dir.woff2", False),
            ("/api/exportfile?dir=20261220_120000&table=dir", True),
        ]
        if hasattr(os, "mkfifo"):
            cases.extend([
                ("/ring/fifo.pcap", True),
                ("/assets/fifo.png", False),
                ("/fonts/fifo.woff2", False),
                ("/api/exportfile?dir=20261220_120000&table=fifo", True),
            ])
        for path, auth in cases:
            with self.subTest(path=path):
                status, body, _ = self._get(path, auth=auth)
                self.assertIn(status, (400, 404), f"Expected 400/404 for {path}, got {status}")
                self._assert_no_leak(body)

    def test_rejects_traversal_and_multi_segment_paths(self):
        raw_cases = [
            ("/ring/../canary.dat", True),
            ("/ring/sub/cap_01.pcap", True),
            ("/ring/usb__", True),
            ("/assets/../canary.dat", False),
            ("/assets/sub/grok_1.png", False),
            ("/fonts/../canary.dat", False),
            ("/fonts/sub/JetBrainsMono-Regular.woff2", False),
            ("/api/exportfile?dir=../outside_bundle&table=wifi", True),
            ("/api/exportfile?dir=20261220_120000&table=../canary", True),
        ]
        for path, auth in raw_cases:
            with self.subTest(path=path):
                status, body = self._raw_get(path, auth=auth)
                self.assertIn(status, (400, 404), f"Expected 400/404 for {path}, got {status}")
                self._assert_no_leak(body)

    def test_blocks_active_json_unauthenticated_while_operator_list_works(self):
        status, body, _ = self._get("/assets/active.json", auth=False)
        self.assertEqual(status, 404)
        self.assertNotIn(self.saved_prompt.encode("utf-8"), body)
        self._assert_no_leak(body)

        # Authenticated /api/operator/list still reads active.json from DECK_DIR/assets/active.json
        status_list, body_list, _ = self._get("/api/operator/list", auth=True)
        self.assertEqual(status_list, 200)
        data = json.loads(body_list.decode("utf-8"))
        self.assertEqual(data["active"]["id"], "grok_1")
        self.assertEqual(data["active"]["name"], "GHOST01")
        self.assertEqual(data["active"]["portrait"], "/assets/grok_1.png")

    def test_extension_allowlists_return_404_for_disallowed_types(self):
        cases = [
            ("/ring/notes.txt", True),
            ("/assets/secret.txt", False),
            ("/assets/active.json", False),
            ("/fonts/notes.txt", False),
            ("/fonts/legacy.ttf", False),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                status, body, _ = self._get(path, auth=auth)
                self.assertEqual(status, 404, f"Expected 404 for {path}, got {status}")
                self._assert_no_leak(body)

    def test_oversized_files_return_413_on_all_four_routes(self):
        deck_server.RING_FILE_MAX_BYTES = 128
        deck_server.ASSET_FILE_MAX_BYTES = 128
        deck_server.FONT_FILE_MAX_BYTES = 128
        deck_server.EXPORT_FILE_MAX_BYTES = 128

        big_data = b"X" * 512
        with open(os.path.join(self.ring_dir, "big.pcap"), "wb") as fh:
            fh.write(big_data)
        with open(os.path.join(self.assets_dir, "big.png"), "wb") as fh:
            fh.write(big_data)
        with open(os.path.join(self.fonts_dir, "big.woff2"), "wb") as fh:
            fh.write(big_data)
        with open(os.path.join(self.bundle_dir, "big.csv"), "wb") as fh:
            fh.write(big_data)

        cases = [
            ("/ring/big.pcap", True),
            ("/assets/big.png", False),
            ("/fonts/big.woff2", False),
            ("/api/exportfile?dir=20261220_120000&table=big", True),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                status, body, _ = self._get(path, auth=auth)
                self.assertEqual(status, 413, f"Expected 413 for {path}, got {status}")
                self._assert_no_leak(body)

    def test_all_four_routes_stream_in_64kib_chunks(self):
        chunk_sz = deck_server.VAULT_VERIFY_CHUNK_SIZE
        payload = os.urandom(chunk_sz * 2 + 1337)
        with open(os.path.join(self.ring_dir, "stream.pcap"), "wb") as fh:
            fh.write(payload)
        with open(os.path.join(self.assets_dir, "stream.mp4"), "wb") as fh:
            fh.write(payload)
        with open(os.path.join(self.fonts_dir, "stream.woff2"), "wb") as fh:
            fh.write(payload)
        with open(os.path.join(self.bundle_dir, "stream.csv"), "wb") as fh:
            fh.write(payload)

        real_open = deck_server._open_confined_file
        cases = [
            ("/ring/stream.pcap", True),
            ("/assets/stream.mp4", False),
            ("/fonts/stream.woff2", False),
            ("/api/exportfile?dir=20261220_120000&table=stream", True),
        ]
        for path, auth in cases:
            with self.subTest(path=path):
                read_sizes = []

                def tracked_open(*args, **kwargs):
                    fh, st, err = real_open(*args, **kwargs)
                    if fh is not None:
                        fh = _ReadTrackingFile(fh, read_sizes)
                    return fh, st, err

                with mock.patch.object(deck_server, "_open_confined_file", side_effect=tracked_open):
                    status, body, _ = self._get(path, auth=auth)

                self.assertEqual(status, 200)
                self.assertEqual(body, payload)
                self.assertGreaterEqual(len(read_sizes), 3)
                self.assertTrue(
                    all(0 < sz <= chunk_sz for sz in read_sizes),
                    f"Expected all read sizes <= {chunk_sz}, got {read_sizes}",
                )


if __name__ == "__main__":
    unittest.main()
