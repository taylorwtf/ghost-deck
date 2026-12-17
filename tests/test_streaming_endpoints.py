#!/usr/bin/env python3
"""Unit, integration, and tracemalloc regression tests for 64 KiB chunked streaming."""

import csv
import hashlib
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import usb_pull  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid)
        );
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi REAL);
        CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
        """
    )
    conn.commit()
    conn.close()


class TestStreamingEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_stream_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)

        self.token = "stream-test-token-0123456789abcdef"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")

        self._orig = (
            deck_server.RFDB,
            deck_server.RING_DIR,
            deck_server.USB_RING,
            deck_server.EXPORT_DIR,
            deck_server.AUTH_TOKEN,
            deck_server.DECK_TOKEN_FILE,
        )
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.EXPORT_DIR = self.export_dir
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
        (
            deck_server.RFDB,
            deck_server.RING_DIR,
            deck_server.USB_RING,
            deck_server.EXPORT_DIR,
            deck_server.AUTH_TOKEN,
            deck_server.DECK_TOKEN_FILE,
        ) = self._orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _auth_headers(self, extra=None):
        h = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        if extra:
            h.update(extra)
        return h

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
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_ring_download_headers_range_and_missing(self):
        payload = os.urandom(200_000)
        usb_payload = os.urandom(150_000)
        with open(os.path.join(self.ring_dir, "cap1.pcap"), "wb") as fh:
            fh.write(payload)
        with open(os.path.join(self.usb_ring, "cap2.dlf"), "wb") as fh:
            fh.write(usb_payload)

        code, body, hdrs = self._request("GET", "/ring/cap1.pcap", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(body, payload)
        self.assertEqual(hdrs.get("Content-Type"), "application/octet-stream")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(hdrs.get("Accept-Ranges"), "bytes")

        # USB ring prefix
        code, body, hdrs = self._request("GET", "/ring/usb__cap2.dlf", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(body, usb_payload)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")

        # Partial byte range request
        code, body, hdrs = self._request(
            "GET",
            "/ring/cap1.pcap",
            headers=self._auth_headers({"Range": "bytes=1000-2023"}),
        )
        self.assertEqual(code, 206)
        self.assertEqual(body, payload[1000:2024])
        self.assertEqual(hdrs.get("Content-Range"), f"bytes 1000-2023/{len(payload)}")

        # Missing file returns 404 with b"{}"
        code, body, hdrs = self._request("GET", "/ring/nonexistent.pcap", headers=self._auth_headers())
        self.assertEqual(code, 404)
        self.assertEqual(body, b"{}")

    def test_exportfile_headers_range_validation_and_missing(self):
        d = os.path.join(self.export_dir, "20261217_1000")
        os.makedirs(d, exist_ok=True)
        csv_bytes = ("ts,src,kind,data\r\n" + "1.0,RF,SCAN,hello\r\n" * 5000).encode("utf-8")
        with open(os.path.join(d, "events.csv"), "wb") as fh:
            fh.write(csv_bytes)

        code, body, hdrs = self._request(
            "GET",
            "/api/exportfile?dir=20261217_1000&table=events",
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(body, csv_bytes)
        self.assertEqual(hdrs.get("Content-Type"), "text/csv; charset=utf-8")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")

        # Partial range
        code, body, hdrs = self._request(
            "GET",
            "/api/exportfile?dir=20261217_1000&table=events",
            headers=self._auth_headers({"Range": "bytes=0-15"}),
        )
        self.assertEqual(code, 206)
        self.assertEqual(body, csv_bytes[:16])

        # Missing file -> 404 b""
        code, body, _ = self._request(
            "GET",
            "/api/exportfile?dir=20261217_1000&table=missing",
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 404)
        self.assertEqual(body, b"")

        # Disallowed characters -> 404 b""
        code, body, _ = self._request(
            "GET",
            "/api/exportfile?dir=../etc&table=passwd",
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 404)
        self.assertEqual(body, b"")

    def test_assets_defaults_unchanged(self):
        code, body, hdrs = self._request("GET", "/assets/nonexistent_file_xyz.png")
        self.assertEqual(code, 404)
        self.assertEqual(body, b"not found")
        self.assertEqual(hdrs.get("Content-Type"), "text/plain")

        # Check an existing asset if present in deck/assets
        assets_dir = os.path.join(DECK_DIR, "assets")
        if os.path.isdir(assets_dir):
            files = [f for f in os.listdir(assets_dir) if os.path.isfile(os.path.join(assets_dir, f))]
            if files:
                code, _, hdrs = self._request("GET", f"/assets/{files[0]}")
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("Cache-Control"), "public, max-age=3600")

    def test_vault_verify_streaming_sha256_prefix_and_md5(self):
        payload = os.urandom(200_000)
        with open(os.path.join(self.ring_dir, "verify_me.pcap"), "wb") as fh:
            fh.write(payload)
        expected_sha = hashlib.sha256(payload).hexdigest()
        expected_md5 = hashlib.md5(payload).hexdigest()

        for candidate in (expected_sha, expected_sha[:32], expected_md5):
            code, body, hdrs = self._request(
                "POST",
                "/api/verify",
                body={"name": "verify_me.pcap", "sha": candidate},
                headers=self._auth_headers(),
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            data = json.loads(body)
            self.assertEqual(data, {"ok": True, "sha": expected_sha, "name": "verify_me.pcap"})

        # Mismatch
        code, body, _ = self._request(
            "POST",
            "/api/verify",
            body={"name": "verify_me.pcap", "sha": "0" * 64},
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"ok": False, "sha": expected_sha, "name": "verify_me.pcap"})

        # Missing
        code, body, _ = self._request(
            "POST",
            "/api/verify",
            body={"name": "nope.pcap", "sha": expected_sha},
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"ok": False, "err": "missing", "name": "nope.pcap"})

    def test_action_export_streaming_csv_and_manifest(self):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO events VALUES (?,?,?,?)",
            [(1700000000.0 + i, "RF", "ALERT", f"msg,{i},\"quoted\"") for i in range(500)],
        )
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (1700000001.0, "SIM0", '{"pci":42}'),
        )
        conn.commit()
        conn.close()

        code, body, _ = self._request(
            "POST",
            "/api/action",
            body={"action": "export"},
            headers=self._auth_headers(),
        )
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertTrue(res["ok"], res)
        exp_dir = res["dir"]
        self.assertTrue(exp_dir.startswith(self.export_dir))

        # paging table was not created -> must not exist as an empty CSV
        self.assertFalse(os.path.exists(os.path.join(exp_dir, "paging.csv")))

        with open(os.path.join(exp_dir, "manifest.json"), "r", encoding="utf-8") as mf:
            manifest = json.load(mf)
        self.assertEqual(manifest["events"][0], 500)
        self.assertEqual(manifest["cells"][0], 1)
        self.assertNotIn("paging", manifest)

        # Verify SHA-256 matches actual file bytes on disk
        for table, (row_count, digest32) in manifest.items():
            fp = os.path.join(exp_dir, f"{table}.csv")
            with open(fp, "rb") as fh:
                raw = fh.read()
            self.assertEqual(digest32, hashlib.sha256(raw).hexdigest()[:32])
            parsed = list(csv.reader(io.StringIO(raw.decode("utf-8"))))
            self.assertEqual(len(parsed) - 1, row_count)

    def test_live_csv_export_streaming_headers_and_content(self):
        conn = sqlite3.connect(self.db_path)
        rows = [(1700000000.0 + i, "RF,SRC", "SCAN", f"val,with,commas,{i}_" + "A" * 50) for i in range(2000)]
        conn.executemany("INSERT INTO events VALUES (?,?,?,?)", rows)
        conn.commit()
        conn.close()

        # Expected exact legacy format
        expected_lines = ["ts,src,kind,data"]
        for r in rows:
            expected_lines.append(",".join(str(x).replace(",", ";") for x in r))
        expected_bytes = "\n".join(expected_lines).encode("utf-8")
        self.assertGreater(len(expected_bytes), 65536)

        code, body, hdrs = self._request("GET", "/api/export/events", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(body, expected_bytes)
        self.assertEqual(hdrs.get("Content-Type"), "text/csv")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(hdrs.get("Connection"), "close")

        # Empty table -> header only, no trailing newline
        code, body, _ = self._request("GET", "/api/export/gnss", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(body, b"ts,lat,lon,alt,sats,cn0")

        # Unknown kind -> 404 b"{}"
        code, body, _ = self._request("GET", "/api/export/unknown", headers=self._auth_headers())
        self.assertEqual(code, 404)
        self.assertEqual(body, b"{}")

    def test_tracemalloc_bounded_memory_regression(self):
        # 4 MiB synthetic capture
        cap_size = 4 * 1024 * 1024
        chunk = os.urandom(65536)
        cap_path = os.path.join(self.ring_dir, "big_cap.pcap")
        with open(cap_path, "wb") as fh:
            for _ in range(cap_size // len(chunk)):
                fh.write(chunk)

        # 1. vault_verify peak memory well below 4 MiB (< 512 KiB)
        tracemalloc.start()
        res = deck_server.vault_verify("big_cap.pcap", "")
        _, verify_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(res["name"], "big_cap.pcap")
        self.assertLess(verify_peak, 512 * 1024, f"vault_verify peak too high: {verify_peak}")

        # 2. 15,000 SQLite events (~1.5 MiB CSV) via action export & csv_export_iter
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO events VALUES (?,?,?,?)",
            ((1700000000.0 + i, "RF", "SCAN", f"row_{i}_" + "x" * 70) for i in range(15000)),
        )
        conn.commit()
        conn.close()

        tracemalloc.start()
        exp_res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        _, export_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertTrue(exp_res["ok"])
        self.assertLess(export_peak, 512 * 1024, f"action export peak too high: {export_peak}")

        tracemalloc.start()
        total_bytes = 0
        for c_bytes in deck_server.csv_export_iter("events"):
            self.assertLessEqual(len(c_bytes), 65536)
            total_bytes += len(c_bytes)
        _, stream_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertGreater(total_bytes, 1_200_000)
        self.assertLess(stream_peak, 512 * 1024, f"csv_export_iter peak too high: {stream_peak}")


class TestUsbPullStreaming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_usb_pull_test_")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.files = {}
        self.truncated_files = set()

        files_map = self.files
        truncated_set = self.truncated_files

        class BridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/":
                    links = "".join(f'<a href="{name}">{name}</a>\n' for name in files_map)
                    body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name not in files_map:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = files_map[name]
                if name in truncated_set:
                    # Advertise full Content-Length, send only half, then close
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data[: len(data) // 2])
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                for i in range(0, len(data), 65536):
                    self.wfile.write(data[i : i + 65536])

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        self._orig = (usb_pull.BASE, usb_pull.OUT, usb_pull.STATE_FILE, usb_pull.CAP)
        usb_pull.BASE = f"http://127.0.0.1:{self.port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE_FILE = self.state_file
        usb_pull.CAP = 250 * 1024 * 1024

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        usb_pull.BASE, usb_pull.OUT, usb_pull.STATE_FILE, usb_pull.CAP = self._orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sync_streams_captures_and_cleans_up_truncated_part(self):
        good_pcap = os.urandom(200_000)
        good_dlf = os.urandom(150_000)
        bad_pcap = os.urandom(200_000)
        self.files["good.pcap"] = good_pcap
        self.files["good.dlf"] = good_dlf
        self.files["truncated.pcap"] = bad_pcap
        self.files["ignore.txt"] = b"not a capture"
        self.truncated_files.add("truncated.pcap")

        got = usb_pull.sync()
        self.assertEqual(got, 2)

        with open(os.path.join(self.out_dir, "good.pcap"), "rb") as fh:
            self.assertEqual(fh.read(), good_pcap)
        with open(os.path.join(self.out_dir, "good.dlf"), "rb") as fh:
            self.assertEqual(fh.read(), good_dlf)
        # Truncated file and its .part must NOT exist in USB_RING
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "truncated.pcap")))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "truncated.pcap.part")))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "ignore.txt")))

        with open(self.state_file, "r", encoding="utf-8") as sf:
            st = json.load(sf)
        self.assertEqual(st["pulled"], 2)
        self.assertEqual(st["files"], 2)

    def test_sync_tracemalloc_bounded_memory(self):
        payload = os.urandom(65536) * 64  # 4 MiB
        self.files["large_4m.pcap"] = payload

        tracemalloc.start()
        got = usb_pull.sync()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(got, 1)
        self.assertEqual(os.path.getsize(os.path.join(self.out_dir, "large_4m.pcap")), len(payload))
        self.assertLess(peak, 512 * 1024, f"usb_pull.sync peak too high: {peak}")


if __name__ == "__main__":
    unittest.main()
