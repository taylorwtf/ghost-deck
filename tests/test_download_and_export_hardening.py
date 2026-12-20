#!/usr/bin/env python3
"""Tests for confined file streaming, RFC 4180 CSV exports, HTTP 500 DB errors, and bounded alerts."""

import csv
import gc
import hashlib
import http.client
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import tracemalloc
import unittest
import urllib.error
import urllib.request
import warnings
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
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        self.acks_path = os.path.join(self.tmpdir, "acks.json")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)

        # Outside canary file and directory for symlink escape tests
        self.canary_path = os.path.join(self.tmpdir, "outside_secret.txt")
        self.canary_bytes = b"SECRET-OUTSIDE-ROOT\n"
        with open(self.canary_path, "wb") as fh:
            fh.write(self.canary_bytes)

        self.outside_dir = os.path.join(self.tmpdir, "outside_dir")
        os.makedirs(self.outside_dir, exist_ok=True)
        with open(os.path.join(self.outside_dir, "wifi.csv"), "wb") as fh:
            fh.write(b"secret,csv\n1,2\n")

        self.token = "download-hardening-token-0123456789abcdef"
        self._orig = {
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "RFDB": deck_server.RFDB,
            "ALERTS_JSONL": deck_server.ALERTS_JSONL,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DOWNLOAD_MAX_BYTES": deck_server.DOWNLOAD_MAX_BYTES,
            "ALERTS_MAX_ENTRIES": deck_server.ALERTS_MAX_ENTRIES,
        }

        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.RFDB = self.db_path
        deck_server.ALERTS_JSONL = self.alerts_path
        deck_server.ACKS_FILE = self.acks_path
        deck_server.AUTH_TOKEN = self.token
        deck_server._ALERTS_TAILER.reset()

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
        deck_server._ALERTS_TAILER.reset()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), e.read()

    def _stream_get_sha_and_len(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", path, headers={"Authorization": f"Bearer {self.token}"})
            resp = conn.getresponse()
            headers = dict(resp.getheaders())
            sha = hashlib.sha256()
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                sha.update(chunk)
                total += len(chunk)
            return resp.status, headers, total, sha.hexdigest()
        finally:
            conn.close()

    def test_symlinks_outside_root_rejected_across_ring_usb_and_exportdir(self):
        os.symlink(self.canary_path, os.path.join(self.ring_dir, "escape.pcap"))
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, "escape_usb.pcap"))
        bundle_dir = os.path.join(self.export_dir, "20261220_120000")
        os.makedirs(bundle_dir, exist_ok=True)
        os.symlink(self.canary_path, os.path.join(bundle_dir, "wifi.csv"))
        os.symlink(self.outside_dir, os.path.join(self.export_dir, "linked_bundle"))

        for path in (
            "/ring/escape.pcap",
            "/ring/usb__escape_usb.pcap",
            "/api/exportfile?dir=20261220_120000&table=wifi",
            "/api/exportfile?dir=linked_bundle&table=wifi",
        ):
            code, _, body = self._get(path)
            self.assertIn(code, (403, 404), f"Expected 403/404 for {path}, got {code}")
            self.assertNotIn(self.canary_bytes, body)
            self.assertNotIn(b"secret,csv", body)

    def test_ring_rejects_directories_traversal_and_oversized_files(self):
        os.makedirs(os.path.join(self.ring_dir, "subdir"), exist_ok=True)
        code, _, _ = self._get("/ring/subdir")
        self.assertIn(code, (403, 404))

        for bad_path in ("/ring/../outside_secret.txt", "/ring/usb__../outside_secret.txt", "/ring/usb__"):
            code, _, body = self._get(bad_path)
            self.assertIn(code, (403, 404), f"Expected 403/404 for {bad_path}, got {code}")
            self.assertNotIn(self.canary_bytes, body)

        deck_server.DOWNLOAD_MAX_BYTES = 1024
        with open(os.path.join(self.ring_dir, "too_big.pcap"), "wb") as fh:
            fh.write(b"Z" * 2048)
        code, _, body = self._get("/ring/too_big.pcap")
        self.assertEqual(code, 413)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "file too large")

    def test_4mib_streaming_ring_and_exportfile_low_ram_and_no_resource_warnings(self):
        size_4mib = 4 * 1024 * 1024
        ring_path = os.path.join(self.ring_dir, "capture_4m.pcap")
        usb_path = os.path.join(self.usb_ring_dir, "usb_4m.pcap")
        bundle_dir = os.path.join(self.export_dir, "20261220_130000")
        os.makedirs(bundle_dir, exist_ok=True)
        export_path = os.path.join(bundle_dir, "wifi.csv")

        expected_sha = hashlib.sha256()
        block = (b"0123456789abcdef" * 4096)  # 64 KiB deterministic block
        for path in (ring_path, usb_path, export_path):
            h = hashlib.sha256()
            with open(path, "wb") as fh:
                for _ in range(size_4mib // len(block)):
                    fh.write(block)
                    h.update(block)
            expected_sha = h.hexdigest()

        fd_dir = "/proc/self/fd"
        fds_before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for path, expected_disp in (
                ("/ring/capture_4m.pcap", 'attachment; filename="capture_4m.pcap"'),
                ("/ring/usb__usb_4m.pcap", 'attachment; filename="usb__usb_4m.pcap"'),
                ("/api/exportfile?dir=20261220_130000&table=wifi", 'attachment; filename="20261220_130000_wifi.csv"'),
            ):
                gc.collect()
                tracemalloc.start()
                try:
                    status, headers, total, got_sha = self._stream_get_sha_and_len(path)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()

                self.assertEqual(status, 200, f"Failed for {path}")
                self.assertEqual(total, size_4mib)
                self.assertEqual(got_sha, expected_sha)
                self.assertEqual(headers.get("Content-Length"), str(size_4mib))
                self.assertEqual(headers.get("Content-Disposition"), expected_disp)
                self.assertLess(
                    peak,
                    1024 * 1024,
                    f"Peak Python RAM for {path} was {peak} bytes (>= 1 MiB)",
                )
            gc.collect()

        res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(res_warnings, [], f"Unexpected ResourceWarnings: {res_warnings}")
        if fds_before is not None:
            fds_after = len(os.listdir(fd_dir))
            self.assertLessEqual(fds_after, fds_before + 2, f"FD leak: before={fds_before}, after={fds_after}")

    def test_broken_pipe_during_streaming_closes_fd_cleanly(self):
        ring_path = os.path.join(self.ring_dir, "disconnect.pcap")
        with open(ring_path, "wb") as fh:
            fh.write(b"A" * (512 * 1024))

        fd_dir = "/proc/self/fd"
        fds_before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for exc_cls in (BrokenPipeError, ConnectionResetError):
                fake_handler = mock.MagicMock(spec=deck_server.H)
                fake_handler.wfile = mock.MagicMock()
                fake_handler.wfile.write.side_effect = exc_cls("client disconnected")
                deck_server.H._send_confined_file(
                    fake_handler,
                    self.ring_dir,
                    ("disconnect.pcap",),
                    "application/octet-stream",
                    "disconnect.pcap",
                )
            gc.collect()

        res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(res_warnings, [])
        if fds_before is not None:
            self.assertEqual(len(os.listdir(fd_dir)), fds_before)

    def test_content_disposition_sanitizes_injection_characters(self):
        self.assertEqual(
            deck_server._content_disposition_header('evil"\r\nX-Injected: yes.csv'),
            'attachment; filename="evil_X-Injected_yes.csv"',
        )
        self.assertEqual(
            deck_server._content_disposition_header("../../etc/passwd"),
            'attachment; filename="passwd"',
        )
        self.assertEqual(
            deck_server._content_disposition_header("..."),
            'attachment; filename="download"',
        )

    def test_api_export_wifi_rfc4180_csv_roundtrip_and_headers(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT, note TEXT, rssi INT)")
        expected_rows = [
            ["bssid", "ssid", "note", "rssi"],
            ["aa:bb:cc:dd:ee:01", "Cafe, Free Wi-Fi", 'Said "hello"', "-55"],
            ["aa:bb:cc:dd:ee:02", "Line1\nLine2", "", "-70"],
            ["aa:bb:cc:dd:ee:03", 'Quote,"Comma"\nNewline', "", ""],
        ]
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "Cafe, Free Wi-Fi", 'Said "hello"', -55),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:02", "Line1\nLine2", None, -70),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:03", 'Quote,"Comma"\nNewline', None, None),
        )
        conn.commit()
        conn.close()

        code, headers, body = self._get("/api/export/wifi")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("Content-Disposition"), 'attachment; filename="wifi.csv"')
        self.assertIn("text/csv", headers.get("Content-Type", ""))

        parsed = list(csv.reader(io.StringIO(body.decode("utf-8"))))
        self.assertEqual(parsed, expected_rows)

    def test_api_export_returns_http_500_json_on_missing_table_or_db_error(self):
        # Empty DB with no events or gnss table
        conn = sqlite3.connect(self.db_path)
        conn.commit()
        conn.close()

        for path in ("/api/export/events", "/api/export/geojson"):
            code, headers, body = self._get(path)
            self.assertEqual(code, 500, f"Expected 500 for {path}, got {code}")
            self.assertIn("application/json", headers.get("Content-Type", ""))
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload, {"error": "internal server error"})

        # Also verify healthy /api/export/geojson returns 200 + Content-Disposition
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
        conn.execute("INSERT INTO gnss VALUES (1.0, 37.7, -122.4, 10.0, 8, 35.0)")
        conn.commit()
        conn.close()

        code, headers, body = self._get("/api/export/geojson")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("Content-Disposition"), 'attachment; filename="gnss.geojson"')
        geo = json.loads(body.decode("utf-8"))
        self.assertEqual(geo["type"], "FeatureCollection")
        self.assertEqual(len(geo["features"]), 1)

    def test_alerts_state_bounded_and_export_serves_cached_bytes(self):
        deck_server.ALERTS_MAX_ENTRIES = 100
        deck_server._ALERTS_TAILER.reset()

        total_records = 2500
        with open(self.alerts_path, "w", encoding="utf-8") as fh:
            for i in range(total_records):
                fh.write(json.dumps({"id": f"alr_{i}", "ts": float(i)}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as fh:
            json.dump({"alr_2499": "ACK"}, fh)

        code1, _, body1 = self._get("/api/alerts_export")
        self.assertEqual(code1, 200)
        data1 = json.loads(body1.decode("utf-8"))

        self.assertEqual(len(deck_server._ALERTS_STATE["alerts"]), 100)
        self.assertEqual(deck_server.alerts_count(), total_records)
        self.assertEqual(len(data1["alerts"]), 100)
        self.assertEqual(data1["alerts"][0]["id"], "alr_2400")
        self.assertEqual(data1["alerts"][-1]["id"], "alr_2499")
        self.assertEqual(data1["acks"], {"alr_2499": "ACK"})
        expected_sha = hashlib.sha256(
            json.dumps({"alerts": data1["alerts"], "acks": data1["acks"]}, sort_keys=True).encode("utf-8")
        ).hexdigest()
        self.assertEqual(data1["sha256"], expected_sha)

        # Repeated requests must serve cached bytes without rebuilding payload
        with mock.patch.object(
            deck_server,
            "_build_alerts_export_payload",
            side_effect=AssertionError("cache should have been hit"),
        ):
            cached_bytes = deck_server.alerts_export_bytes()
            self.assertEqual(cached_bytes, body1)
            code2, _, body2 = self._get("/api/alerts_export")
            self.assertEqual(code2, 200)
            self.assertEqual(body2, body1)

        # Appending a new alert invalidates cache and keeps deque bounded at maxlen=100
        with open(self.alerts_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": "alr_2500", "ts": 2500.0}) + "\n")

        code3, _, body3 = self._get("/api/alerts_export")
        self.assertEqual(code3, 200)
        data3 = json.loads(body3.decode("utf-8"))
        self.assertEqual(len(data3["alerts"]), 100)
        self.assertEqual(data3["alerts"][0]["id"], "alr_2401")
        self.assertEqual(data3["alerts"][-1]["id"], "alr_2500")
        self.assertNotEqual(data3["sha256"], data1["sha256"])


if __name__ == "__main__":
    unittest.main()
