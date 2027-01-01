#!/usr/bin/env python3
"""Unit and integration tests for per-route IP_TOS socket marking in deck/deck_server.py."""

import errno
import http.client
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
from deck.lab.net_mesh_probe import htb_qos  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute(
        "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
        "VALUES ('aa:bb:cc:dd:ee:ff', 'test-ap', 6, 2437, -55, 'WPA2', 'TestVendor', 1000.0, 2000.0)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT, txt TEXT)")
    conn.commit()
    conn.close()


class TestIpTosHelpers(unittest.TestCase):
    def test_route_ip_tos_classification(self):
        # Control routes -> 0x10 (CONTROL_IP_TOS)
        for path in (
            "/api/meta",
            "/api/meta?foo=1",
            "/api/stage2",
            "/api/telemetry",
            "/api/exports",
            "/api/ring",
            "/",
            "/index.html",
            "",
            None,
        ):
            with self.subTest(control_path=path):
                self.assertEqual(deck_server._route_ip_tos(path), deck_server.CONTROL_IP_TOS)
                self.assertEqual(deck_server._route_ip_tos(path), 0x10)

        # Bulk routes -> 0x00 (BULK_IP_TOS)
        for path in (
            "/ring/bench.bin",
            "/ring/usb__seg001.dlf",
            "/ring/bench.bin?download=1",
            "/api/export/wifi",
            "/api/export/geojson?node_id=local",
            "/api/export/cells",
            "/api/exportfile",
            "/api/exportfile?dir=20260101_000000&table=wifi",
        ):
            with self.subTest(bulk_path=path):
                self.assertEqual(deck_server._route_ip_tos(path), deck_server.BULK_IP_TOS)
                self.assertEqual(deck_server._route_ip_tos(path), 0x00)

    def test_set_socket_ip_tos_ipv4_and_safe_fallbacks(self):
        # Real IPv4 socket applies IP_TOS cleanly
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.assertTrue(deck_server._set_socket_ip_tos(s, deck_server.CONTROL_IP_TOS))
            self.assertEqual(s.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC, 0x10)
            self.assertTrue(deck_server._set_socket_ip_tos(s, deck_server.BULK_IP_TOS))
            self.assertEqual(s.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC, 0x00)
        finally:
            s.close()

        # Closed IPv4 socket returns False without raising
        self.assertFalse(deck_server._set_socket_ip_tos(s, deck_server.CONTROL_IP_TOS))

        # None returns False without raising
        self.assertFalse(deck_server._set_socket_ip_tos(None, deck_server.CONTROL_IP_TOS))

        # Non-IPv4 socket skips setsockopt and returns False
        fake_v6 = mock.Mock()
        fake_v6.family = socket.AF_INET6
        self.assertFalse(deck_server._set_socket_ip_tos(fake_v6, deck_server.CONTROL_IP_TOS))
        fake_v6.setsockopt.assert_not_called()

        # OSError from setsockopt is caught and returns False
        fake_err = mock.Mock()
        fake_err.family = socket.AF_INET
        fake_err.setsockopt.side_effect = OSError(errno.ENOPROTOOPT, "Protocol not available")
        self.assertFalse(deck_server._set_socket_ip_tos(fake_err, deck_server.CONTROL_IP_TOS))


class TestDeckServerIpTosIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_iptos_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        for d in (self.sent_dir, self.ring_dir, self.usb_ring, self.export_dir):
            os.makedirs(d, exist_ok=True)

        self.ring_payload = b"R" * 65536
        with open(os.path.join(self.ring_dir, "bench.bin"), "wb") as fh:
            fh.write(self.ring_payload)

        bundle_dir = os.path.join(self.export_dir, "20260101_000000")
        os.makedirs(bundle_dir, exist_ok=True)
        self.export_csv = b"bssid,ssid\naa:bb:cc:dd:ee:ff,test-ap\n"
        with open(os.path.join(bundle_dir, "wifi.csv"), "wb") as fh:
            fh.write(self.export_csv)

        self.token = "iptos-test-token-0123456789abcdef0123456"
        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "DECK_DIR": deck_server.DECK_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "H_timeout": deck_server.H.timeout,
        }

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.DECK_DIR = self.tmpdir
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()
        self._servers = []

    def tearDown(self):
        for srv, thr in self._servers:
            srv.shutdown()
            srv.server_close()
            thr.join(timeout=3)
        deck_server.H.timeout = self._orig["H_timeout"]
        for k, v in self._orig.items():
            if k != "H_timeout":
                setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_server(self, handler_cls=None):
        srv = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            handler_cls or deck_server.H,
            max_workers=8,
        )
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self._servers.append((srv, thr))
        return srv, srv.server_address[1]

    def _auth_headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_per_route_ip_tos_on_meta_ring_export_and_exportfile(self):
        recorded = []
        orig_send_response = deck_server.H.send_response

        class _RecordingHandler(deck_server.H):
            def send_response(self, code, message=None):
                tos = self.connection.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC
                recorded.append((self.path, code, tos))
                return orig_send_response(self, code, message)

        _, port = self._start_server(_RecordingHandler)

        cases = [
            ("/api/meta", 0x10),
            ("/ring/bench.bin", 0x00),
            ("/api/export/wifi", 0x00),
            ("/api/exportfile?dir=20260101_000000&table=wifi", 0x00),
        ]

        for path, expected_tos in cases:
            recorded.clear()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", path, headers=self._auth_headers())
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200, f"GET {path} failed with {resp.status}: {body!r}")
                self.assertGreater(len(body), 0)
            finally:
                conn.close()

            self.assertTrue(recorded, f"Expected send_response to be recorded for {path}")
            rec_path, rec_code, rec_tos = recorded[-1]
            self.assertEqual(rec_path, path)
            self.assertEqual(rec_code, 200)
            self.assertEqual(
                rec_tos,
                expected_tos,
                f"Expected IP_TOS {hex(expected_tos)} for {path}, got {hex(rec_tos)}",
            )

    def test_keepalive_socket_resets_ip_tos_from_control_to_bulk(self):
        recorded = []
        orig_send_response = deck_server.H.send_response

        class _KeepAliveRecordingHandler(deck_server.H):
            protocol_version = "HTTP/1.1"

            def send_response(self, code, message=None):
                tos = self.connection.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC
                recorded.append((self.path, self.connection.fileno(), code, tos))
                return orig_send_response(self, code, message)

        _, port = self._start_server(_KeepAliveRecordingHandler)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            # 1. Control request sets socket IP_TOS to 0x10
            conn.request(
                "GET",
                "/api/meta",
                headers={**self._auth_headers(), "Connection": "keep-alive"},
            )
            r1 = conn.getresponse()
            b1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertIn("watch", json.loads(b1.decode("utf-8")))

            # 2. Bulk /ring/ request on the SAME keep-alive socket must reset IP_TOS to 0x00
            conn.request(
                "GET",
                "/ring/bench.bin",
                headers={**self._auth_headers(), "Connection": "keep-alive"},
            )
            r2 = conn.getresponse()
            b2 = r2.read()
            self.assertEqual(r2.status, 200)
            self.assertEqual(b2, self.ring_payload)

            # 3. Bulk /api/exportfile on the SAME keep-alive socket must remain 0x00
            conn.request(
                "GET",
                "/api/exportfile?dir=20260101_000000&table=wifi",
                headers={**self._auth_headers(), "Connection": "close"},
            )
            r3 = conn.getresponse()
            b3 = r3.read()
            self.assertEqual(r3.status, 200)
            self.assertEqual(b3, self.export_csv)
        finally:
            conn.close()

        self.assertEqual(len(recorded), 3)
        # Verify all 3 requests shared the exact same server-side socket fd
        self.assertEqual(recorded[0][1], recorded[1][1])
        self.assertEqual(recorded[1][1], recorded[2][1])
        self.assertEqual(recorded[0][3], 0x10)
        self.assertEqual(recorded[1][3], 0x00)
        self.assertEqual(recorded[2][3], 0x00)

    def test_setsockopt_oserror_does_not_drop_requests(self):
        _, port = self._start_server()

        real_set_tos = deck_server._set_socket_ip_tos

        def _failing_setsockopt(sock, tos):
            fake = mock.Mock()
            fake.family = socket.AF_INET
            fake.setsockopt.side_effect = OSError(errno.ENOPROTOOPT, "unsupported")
            return real_set_tos(fake, tos)

        with mock.patch.object(deck_server, "_set_socket_ip_tos", side_effect=_failing_setsockopt):
            for path in ("/api/meta", "/ring/bench.bin"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path, headers=self._auth_headers())
                    resp = conn.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertGreater(len(body), 0)
                finally:
                    conn.close()

    def test_htb_qos_phase_against_deck_server_marks_control_and_bulk(self):
        observed_tos = {}
        orig_send_response = deck_server.H.send_response

        class _UnauthLoopbackHandler(deck_server.H):
            def _is_protected_path(self, path_only):
                if path_only in ("/api/meta", "/ring/bench.bin"):
                    return False
                return super()._is_protected_path(path_only)

            def send_response(self, code, message=None):
                tos = self.connection.getsockopt(socket.IPPROTO_IP, socket.IP_TOS) & 0xFC
                observed_tos[self.path] = tos
                return orig_send_response(self, code, message)

        _, port = self._start_server(_UnauthLoopbackHandler)

        phase = htb_qos.measure_control_and_bulk_phase(
            control_url=f"http://127.0.0.1:{port}/api/meta",
            bulk_url=f"http://127.0.0.1:{port}/ring/bench.bin",
            samples=6,
        )
        self.assertEqual(phase["status"], "OK")
        self.assertEqual(phase["samples_ok"], 6)
        self.assertIsNotNone(phase["rtt_ms"]["p95"])
        self.assertLess(phase["rtt_ms"]["p95"], 100.0)
        self.assertGreater(phase["bulk"]["bytes_transferred"], 0)
        self.assertEqual(observed_tos.get("/api/meta"), deck_server.CONTROL_IP_TOS)
        self.assertEqual(observed_tos.get("/ring/bench.bin"), deck_server.BULK_IP_TOS)


if __name__ == "__main__":
    unittest.main()
