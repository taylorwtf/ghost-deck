#!/usr/bin/env python3
"""Unit tests for server-side IP_TOS marking on deck_server.py control and bulk routes."""

import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_minimal_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestDeckServerTosHelpers(unittest.TestCase):
    def test_route_response_tos_classification(self) -> None:
        self.assertEqual(deck_server._route_response_tos("/api/meta"), deck_server.CONTROL_IP_TOS)
        self.assertEqual(deck_server._route_response_tos("/api/health"), deck_server.CONTROL_IP_TOS)
        self.assertEqual(deck_server._route_response_tos("/api/export/wifi"), deck_server.BULK_IP_TOS)
        self.assertEqual(deck_server._route_response_tos("/api/export/geojson"), deck_server.BULK_IP_TOS)
        self.assertEqual(deck_server._route_response_tos("/api/exportfile"), deck_server.BULK_IP_TOS)
        self.assertEqual(deck_server._route_response_tos("/ring/sample.pcap"), deck_server.BULK_IP_TOS)
        self.assertIsNone(deck_server._route_response_tos("/api/telemetry"))
        self.assertIsNone(deck_server._route_response_tos("/"))

    def test_set_socket_tos_on_real_ipv4_socket_and_edge_cases(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.assertTrue(deck_server._set_socket_tos(sock, deck_server.CONTROL_IP_TOS))
            self.assertEqual(
                sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC,
                deck_server.CONTROL_IP_TOS,
            )
            self.assertTrue(deck_server._set_socket_tos(sock, deck_server.BULK_IP_TOS))
            self.assertEqual(
                sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC,
                deck_server.BULK_IP_TOS,
            )
        finally:
            sock.close()

        self.assertFalse(deck_server._set_socket_tos(None, deck_server.CONTROL_IP_TOS))

        fake_v6 = mock.Mock(family=socket.AF_INET6)
        self.assertFalse(deck_server._set_socket_tos(fake_v6, deck_server.CONTROL_IP_TOS))
        fake_v6.setsockopt.assert_not_called()

        failing_v4 = mock.Mock(family=socket.AF_INET)
        failing_v4.setsockopt.side_effect = OSError("not supported")
        self.assertFalse(deck_server._set_socket_tos(failing_v4, deck_server.CONTROL_IP_TOS))


class TestDeckServerTosHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_tos_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_minimal_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        with open(os.path.join(self.ring_dir, "sample.pcap"), "wb") as fh:
            fh.write(b"PCAPDATA")

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "tos-test-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.observed_tos = []
        self.preset_tos = None
        test_case = self

        class _RecordingHandler(deck_server.H):
            def setup(self) -> None:
                super().setup()
                if test_case.preset_tos is not None:
                    self.connection.setsockopt(
                        socket.IPPROTO_IP, socket.IP_TOS, test_case.preset_tos
                    )

            def _record_tos(self) -> None:
                path_only = self.path.split("?", 1)[0]
                tos_val = self.connection.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC
                test_case.observed_tos.append((path_only, tos_val))

            def _send(self, code, body, ctype="application/json", extra_headers=None):
                self._record_tos()
                return super()._send(code, body, ctype=ctype, extra_headers=extra_headers)

            def _send_stream(self, code, chunks, ctype="application/octet-stream", extra_headers=None):
                self._record_tos()
                return super()._send_stream(code, chunks, ctype=ctype, extra_headers=extra_headers)

            def log_message(self, _fmt, *_args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path: str, *, authenticated: bool = True) -> int:
        headers = {"Authorization": f"Bearer {self.token}"} if authenticated else {}
        req = urllib.request.Request(self.base_url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read()
                return resp.status
        except urllib.error.HTTPError as exc:
            exc.read()
            return exc.code

    def test_control_routes_set_lowdelay_tos_and_bulk_routes_reset_to_zero(self) -> None:
        # /api/meta (authenticated 200 and unauthenticated 401) -> IP_TOS 0x10
        self.preset_tos = 0x00
        self.assertEqual(self._get("/api/meta", authenticated=True), 200)
        self.assertEqual(self.observed_tos[-1], ("/api/meta", 0x10))

        self.assertEqual(self._get("/api/meta", authenticated=False), 401)
        self.assertEqual(self.observed_tos[-1], ("/api/meta", 0x10))

        # /api/health -> IP_TOS 0x10
        self._get("/api/health", authenticated=True)
        self.assertEqual(self.observed_tos[-1], ("/api/health", 0x10))

        # Bulk export routes must explicitly reset IP_TOS from 0x10 back to 0x00
        self.preset_tos = 0x10
        self.assertEqual(self._get("/api/export/wifi", authenticated=True), 200)
        self.assertEqual(self.observed_tos[-1], ("/api/export/wifi", 0x00))

        self.assertEqual(self._get("/api/export/geojson", authenticated=True), 200)
        self.assertEqual(self.observed_tos[-1], ("/api/export/geojson", 0x00))

        self.assertEqual(self._get("/ring/sample.pcap", authenticated=True), 200)
        self.assertEqual(self.observed_tos[-1], ("/ring/sample.pcap", 0x00))


if __name__ == "__main__":
    unittest.main()
