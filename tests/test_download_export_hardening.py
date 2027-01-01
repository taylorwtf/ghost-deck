#!/usr/bin/env python3
"""Unit and integration tests for confined file streaming, RFC 4180 CSV, HTTP 500 errors, and bounded alerts."""

import csv
import gc
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import tracemalloc
import unittest
import urllib.error
import urllib.request
import warnings
from collections import deque
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestDownloadAndExportHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_dl_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)

        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        self.acks_path = os.path.join(self.tmpdir, "acks.json")

        self.canary_path = os.path.join(self.tmpdir, "canary.secret")
        with open(self.canary_path, "wb") as fh:
            fh.write(b"TOP-SECRET-OUTSIDE-ROOT\n")

        self.token = "download-hardening-token-0123456789abcdef"

        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_rfdb = deck_server.RFDB
        self._orig_alerts = deck_server.ALERTS_JSONL
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_dl_max = deck_server.DOWNLOAD_MAX_BYTES
        self._orig_alerts_max = deck_server.ALERTS_MAX_RETAINED

        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.RFDB = self.db_path
        deck_server.ALERTS_JSONL = self.alerts_path
        deck_server.ACKS_FILE = self.acks_path
        deck_server.AUTH_TOKEN = self.token
        deck_server._ALERTS_TAILER.reset()
        with deck_server._ALERTS_EXPORT_LOCK:
            deck_server._ALERTS_EXPORT_CACHE["version"] = None
            deck_server._ALERTS_EXPORT_CACHE["acks_json"] = None
            deck_server._ALERTS_EXPORT_CACHE["sha256"] = None
            deck_server._ALERTS_EXPORT_CACHE["payload_bytes"] = None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.RFDB = self._orig_rfdb
        deck_server.ALERTS_JSONL = self._orig_alerts
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DOWNLOAD_MAX_BYTES = self._orig_dl_max
        deck_server.ALERTS_MAX_RETAINED = self._orig_alerts_max
        deck_server._ALERTS_TAILER.reset()
        with deck_server._ALERTS_EXPORT_LOCK:
            deck_server._ALERTS_EXPORT_CACHE["version"] = None
            deck_server._ALERTS_EXPORT_CACHE["acks_json"] = None
            deck_server._ALERTS_EXPORT_CACHE["sha256"] = None
            deck_server._ALERTS_EXPORT_CACHE["payload_bytes"] = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

    def test_symlink_rejection_on_ring_usb_ring_and_exportfile(self):
        """Symlinks pointing outside RING_DIR, USB_RING, or EXPORT_DIR return HTTP 403 or 404."""
        os.symlink(self.canary_path, os.path.join(self.ring_dir, "escape.pcap"))
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, "escape_usb.pcap"))

        bundle_dir = os.path.join(self.export_dir, "20261220_120000")
        os.makedirs(bundle_dir, exist_ok=True)
        os.symlink(self.canary_path, os.path.join(bundle_dir, "wifi.csv"))

        outside_bundle = os.path.join(self.tmpdir, "outside_bundle")
        os.makedirs(outside_bundle, exist_ok=True)
        with open(os.path.join(outside_bundle, "wifi.csv"), "wb") as fh:
            fh.write(b"OUTSIDE-BUNDLE-SECRET\n")
        os.symlink(outside_bundle, os.path.join(self.export_dir, "20261220_999999"))

        for path in (
            "/ring/escape.pcap",
            "/ring/usb__escape_usb.pcap",
            "/api/exportfile?dir=20261220_120000&table=wifi",
            "/api/exportfile?dir=20261220_999999&table=wifi",
            "/ring/..%2Fcanary.secret",
        ):
            with self.subTest(path=path):
                code, body, _ = self._get(path)
                self.assertIn(code, (403, 404))
                self.assertNotIn(b"TOP-SECRET-OUTSIDE-ROOT", body)
                self.assertNotIn(b"OUTSIDE-BUNDLE-SECRET", body)

    def test_non_regular_and_oversized_files_rejected(self):
        """Directories and files exceeding DOWNLOAD_MAX_BYTES are rejected cleanly."""
        os.makedirs(os.path.join(self.ring_dir, "subdir.pcap"), exist_ok=True)
        code, _, _ = self._get("/ring/subdir.pcap")
        self.assertIn(code, (403, 404))

        big_path = os.path.join(self.ring_dir, "too_big.pcap")
        with open(big_path, "wb") as fh:
            fh.write(b"X" * 2048)
        deck_server.DOWNLOAD_MAX_BYTES = 1024
        code, body, _ = self._get("/ring/too_big.pcap")
        self.assertEqual(code, 413)
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": "file too large"})

    def test_4mib_streaming_ring_and_exportfile_low_ram_no_resource_warning(self):
        """Streaming 4 MiB via /ring/ and /api/exportfile keeps peak Python RAM < 1 MiB and emits 0 ResourceWarnings."""
        size = 4 * 1024 * 1024
        ring_path = os.path.join(self.ring_dir, "big_4m.pcap")
        bundle_dir = os.path.join(self.export_dir, "20261220_130000")
        os.makedirs(bundle_dir, exist_ok=True)
        export_path = os.path.join(bundle_dir, "wifi.csv")

        block = bytes(range(256)) * 256  # 64 KiB
        expected_sha = hashlib.sha256()
        with open(ring_path, "wb") as f1, open(export_path, "wb") as f2:
            for _ in range(size // len(block)):
                f1.write(block)
                f2.write(block)
                expected_sha.update(block)
        expected_digest = expected_sha.hexdigest()

        for path, expected_fn in (
            ("/ring/big_4m.pcap", "big_4m.pcap"),
            ("/api/exportfile?dir=20261220_130000&table=wifi", "20261220_130000_wifi.csv"),
        ):
            with self.subTest(path=path):
                gc.collect()
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always", ResourceWarning)
                    req = urllib.request.Request(
                        self.base_url + path,
                        headers={"Authorization": f"Bearer {self.token}"},
                    )
                    tracemalloc.start()
                    try:
                        with urllib.request.urlopen(req, timeout=15) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.headers.get("Content-Length"), str(size))
                            cd = resp.headers.get("Content-Disposition", "")
                            self.assertIn("attachment;", cd)
                            self.assertIn(f'filename="{expected_fn}"', cd)
                            got_sha = hashlib.sha256()
                            total = 0
                            while True:
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                got_sha.update(chunk)
                                total += len(chunk)
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                    gc.collect()
                self.assertEqual(total, size)
                self.assertEqual(got_sha.hexdigest(), expected_digest)
                self.assertLess(peak, 1024 * 1024, f"Peak Python RAM {peak} bytes >= 1 MiB for {path}")
                res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
                self.assertEqual(res_warnings, [], f"Unexpected ResourceWarnings: {res_warnings}")

    def test_broken_pipe_during_chunked_streaming_closes_fd_cleanly(self):
        """Client disconnecting mid-stream closes the file descriptor without leaks or errors."""
        ring_path = os.path.join(self.ring_dir, "disconnect.pcap")
        with open(ring_path, "wb") as fh:
            fh.write(b"A" * (512 * 1024))

        fd_dir = "/proc/self/fd"
        fd_before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            raw = (
                f"GET /ring/disconnect.pcap HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer {self.token}\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw)
            first = sock.recv(256)
            self.assertTrue(first.startswith(b"HTTP/1.0 200"))
        finally:
            sock.close()

        # Verify server remains healthy and no FD leak occurred
        code, body, _ = self._get("/ring/disconnect.pcap")
        self.assertEqual(code, 200)
        self.assertEqual(len(body), 512 * 1024)
        if fd_before is not None:
            fd_after = len(os.listdir(fd_dir))
            self.assertLessEqual(fd_after, fd_before + 2)

    def test_content_disposition_filename_sanitization(self):
        """Filename sanitization prevents header injection via quotes, CRLF, or path separators."""
        self.assertEqual(
            deck_server._content_disposition('evil"\r\nX-Injected: 1;name.pcap'),
            'attachment; filename="evil_X-Injected_1_name.pcap"',
        )
        self.assertEqual(
            deck_server._content_disposition("../../etc/passwd"),
            'attachment; filename="passwd"',
        )
        self.assertEqual(
            deck_server._content_disposition("..."),
            'attachment; filename="download"',
        )

    def test_rfc4180_csv_round_trip_with_commas_quotes_newlines_and_nulls(self):
        """/api/export/wifi preserves commas, quotes, embedded newlines, and SQL NULLs as valid RFC 4180 CSV."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE wifi "
            "(bssid TEXT, ssid TEXT, chan INT, rssi INT, vendor TEXT)"
        )
        expected_rows = [
            ["aa:bb:cc:dd:ee:01", 'Cafe, "Free" Wi-Fi', "6", "-42", "Acme, Inc."],
            ["aa:bb:cc:dd:ee:02", "Line1\nLine2\r\nLine3", "11", "", ""],
            ["aa:bb:cc:dd:ee:03", 'Quoted ""already""', "", "-77", 'A "B", C\nD'],
        ]
        conn.executemany(
            "INSERT INTO wifi (bssid, ssid, chan, rssi, vendor) VALUES (?, ?, ?, ?, ?)",
            [
                ("aa:bb:cc:dd:ee:01", 'Cafe, "Free" Wi-Fi', 6, -42, "Acme, Inc."),
                ("aa:bb:cc:dd:ee:02", "Line1\nLine2\r\nLine3", 11, None, None),
                ("aa:bb:cc:dd:ee:03", 'Quoted ""already""', None, -77, 'A "B", C\nD'),
            ],
        )
        conn.commit()
        conn.close()

        code, body, headers = self._get("/api/export/wifi")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("content-type"), "text/csv")
        self.assertIn("attachment;", headers.get("content-disposition", ""))
        self.assertIn('filename="wifi.csv"', headers.get("content-disposition", ""))

        text = body.decode("utf-8")
        self.assertNotIn("None", text)
        parsed = list(csv.reader(io.StringIO(text, newline="")))
        self.assertEqual(parsed[0], ["bssid", "ssid", "chan", "rssi", "vendor"])
        self.assertEqual(parsed[1:], expected_rows)

    def test_export_endpoints_return_http_500_json_on_missing_table_or_db_error(self):
        """/api/export/events and /api/export/geojson return HTTP 500 JSON when tables are missing."""
        # Empty SQLite database with no tables
        sqlite3.connect(self.db_path).close()

        with self.assertRaises(sqlite3.OperationalError):
            deck_server.csv_export("events")
        with self.assertRaises(sqlite3.OperationalError):
            deck_server.geojson_export()

        for path in ("/api/export/events", "/api/export/geojson"):
            with self.subTest(path=path):
                with self.assertLogs("deck_server", level="ERROR") as cm:
                    code, body, headers = self._get(path)
                self.assertEqual(code, 500)
                self.assertEqual(headers.get("content-type"), "application/json")
                self.assertEqual(json.loads(body.decode("utf-8")), {"error": "internal server error"})
                self.assertTrue(any(path in msg for msg in cm.output))

    def test_alerts_state_bounded_and_export_serves_cached_bytes(self):
        """_ALERTS_STATE['alerts'] is bounded by ALERTS_MAX_RETAINED and /api/alerts_export serves cached bytes."""
        self.assertIsInstance(deck_server._ALERTS_STATE["alerts"], deque)
        cap = 50
        deck_server.ALERTS_MAX_RETAINED = cap
        deck_server._ALERTS_TAILER.reset()

        total_records = 300
        with open(self.alerts_path, "w", encoding="utf-8") as fh:
            for i in range(total_records):
                fh.write(json.dumps({"ts": 1700000000.0 + i, "id": i, "msg": f"alert-{i}"}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as fh:
            json.dump({"1": "ACK"}, fh)

        code1, body1, headers1 = self._get("/api/alerts_export")
        self.assertEqual(code1, 200)
        self.assertEqual(headers1.get("content-type"), "application/json")
        parsed = json.loads(body1.decode("utf-8"))
        self.assertEqual(set(parsed.keys()), {"alerts", "acks", "sha256"})
        self.assertEqual(len(parsed["alerts"]), cap)
        self.assertEqual(parsed["alerts"][0]["id"], total_records - cap)
        self.assertEqual(parsed["alerts"][-1]["id"], total_records - 1)
        self.assertEqual(len(deck_server._ALERTS_STATE["alerts"]), cap)
        self.assertEqual(deck_server.alerts_count(), total_records)

        # Verify SHA-256 matches {"alerts": ..., "acks": ...}
        expected_sha = hashlib.sha256(
            json.dumps({"alerts": parsed["alerts"], "acks": parsed["acks"]}, sort_keys=True).encode("utf-8")
        ).hexdigest()
        self.assertEqual(parsed["sha256"], expected_sha)

        # Repeated request serves cached bytes without re-serializing alerts or recomputing sha256
        cached_ref = deck_server._ALERTS_EXPORT_CACHE["payload_bytes"]
        self.assertEqual(cached_ref, body1)
        with mock.patch("deck_server.hashlib.sha256", side_effect=AssertionError("sha256 should not run on cache hit")):
            code2, body2, _ = self._get("/api/alerts_export")
            self.assertEqual(code2, 200)
            self.assertEqual(body2, body1)
            self.assertIs(deck_server.alerts_export_bytes(), cached_ref)


if __name__ == "__main__":
    unittest.main()
