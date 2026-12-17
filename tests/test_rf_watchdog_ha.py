#!/usr/bin/env python3
"""Unit and integration tests for Home Assistant push TLS enforcement in deck/rf_watchdog.py."""

import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


class _CaptureHandler(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        self.__class__.received.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": json.loads(body.decode("utf-8")) if body else None,
            }
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, format, *args):  # noqa: A002
        return


class _IPv6HTTPServer(HTTPServer):
    address_family = socket.AF_INET6


def _generate_test_certs(cert_dir, san_value="IP:127.0.0.1"):
    """Generate an ephemeral CA and leaf certificate signed by that CA using openssl."""
    ca_key = os.path.join(cert_dir, "ca.key")
    ca_cert = os.path.join(cert_dir, "ca.pem")
    srv_key = os.path.join(cert_dir, "server.key")
    srv_csr = os.path.join(cert_dir, "server.csr")
    srv_cert = os.path.join(cert_dir, "server.pem")
    ext_file = os.path.join(cert_dir, "ext.cnf")

    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", ca_key, "-out", ca_cert, "-days", "1",
            "-subj", "/CN=GhostDeckTestCA",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl", "req", "-newkey", "rsa:2048", "-nodes",
            "-keyout", srv_key, "-out", srv_csr,
            "-subj", "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    with open(ext_file, "w", encoding="utf-8") as fh:
        fh.write(f"subjectAltName={san_value}\n")
        fh.write("extendedKeyUsage=serverAuth\n")
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", srv_csr,
            "-CA", ca_cert, "-CAkey", ca_key, "-CAcreateserial",
            "-out", srv_cert, "-days", "1", "-extfile", ext_file,
        ],
        check=True,
        capture_output=True,
    )
    return ca_cert, srv_cert, srv_key


class TestRfWatchdogHaPush(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_ha_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        self.token = "synthetic-ha-bearer-token-9876543210"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")

        self._orig_token_file = rf_watchdog.HA_TOKEN_FILE
        rf_watchdog.HA_TOKEN_FILE = self.token_file
        rf_watchdog._HA_WARNED.clear()
        _CaptureHandler.received = []

    def tearDown(self):
        rf_watchdog.HA_TOKEN_FILE = self._orig_token_file
        rf_watchdog._HA_WARNED.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_wire_capture(self, env_overrides):
        """Redirect socket.create_connection to a local TCP listener and return raw wire bytes."""
        captured = bytearray()
        ready = threading.Event()
        done = threading.Event()

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)
        srv.settimeout(1.0)

        def accept_once():
            ready.set()
            try:
                conn, _ = srv.accept()
                conn.settimeout(0.5)
                try:
                    data = conn.recv(8192)
                    if data:
                        captured.extend(data)
                finally:
                    conn.close()
            except OSError:
                pass
            finally:
                srv.close()
                done.set()

        t = threading.Thread(target=accept_once, daemon=True)
        t.start()
        ready.wait(timeout=2)

        real_create_connection = socket.create_connection

        def redirected_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
            return real_create_connection(("127.0.0.1", port), timeout=timeout, source_address=source_address)

        new_env = dict(os.environ)
        for key, val in env_overrides.items():
            if val is None:
                new_env.pop(key, None)
            else:
                new_env[key] = val

        with mock.patch.dict(os.environ, new_env, clear=True):
            with mock.patch("socket.create_connection", side_effect=redirected_create_connection):
                result = rf_watchdog.ha_push(
                    "sensor.rfdeck_link", "LIVE", {"deck": "test-unit", "cycle": 1}
                )

        # Wake up listener if no connection was attempted
        if not done.is_set():
            try:
                with real_create_connection(("127.0.0.1", port), timeout=0.5):
                    pass
            except OSError:
                pass
        t.join(timeout=2)
        return result, bytes(captured)

    def test_missing_url_disables_push_and_warns_once(self):
        env = dict(os.environ)
        env.pop("DECK_HA_URL", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("urllib.request.urlopen") as mock_open:
                with self.assertLogs("rf_watchdog", level="WARNING") as cm:
                    self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"cycle": 1}))
                    self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"cycle": 2}))
                self.assertEqual(len(cm.output), 1)
                self.assertIn("DECK_HA_URL", cm.output[0])
                mock_open.assert_not_called()

    def test_missing_or_empty_token_fails_closed(self):
        missing_token = os.path.join(self.tmpdir, "does_not_exist")
        rf_watchdog.HA_TOKEN_FILE = missing_token
        with mock.patch.dict(os.environ, {"DECK_HA_URL": "https://ha.example.com:8123"}, clear=False):
            with mock.patch("urllib.request.urlopen") as mock_open:
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
                mock_open.assert_not_called()

        empty_token = os.path.join(self.tmpdir, "empty_token")
        with open(empty_token, "w", encoding="utf-8") as fh:
            fh.write("   \n")
        rf_watchdog.HA_TOKEN_FILE = empty_token
        with mock.patch.dict(os.environ, {"DECK_HA_URL": "https://ha.example.com:8123"}, clear=False):
            with mock.patch("urllib.request.urlopen") as mock_open:
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
                mock_open.assert_not_called()

    def test_rejects_non_loopback_http_and_bad_schemes(self):
        bad_urls = [
            "http://172.20.10.8:8123",
            "http://192.168.137.1:8123",
            "http://example.com:8123",
            "http://localhost:8123",
            "file:///etc/passwd",
            "ftp://127.0.0.1:8123",
            "https://ha.example.com:notaport",
            "https://",
        ]
        for bad_url in bad_urls:
            with self.subTest(url=bad_url):
                rf_watchdog._HA_WARNED.clear()
                with mock.patch.dict(os.environ, {"DECK_HA_URL": bad_url}, clear=False):
                    with mock.patch("urllib.request.urlopen") as mock_open:
                        with self.assertLogs("rf_watchdog", level="WARNING"):
                            self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
                        mock_open.assert_not_called()

    def test_loopback_http_ipv4_tunnel_allowed_and_entity_encoded(self):
        httpd = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.dict(
                os.environ,
                {"DECK_HA_URL": f"http://127.0.0.1:{port}/ha/"},
                clear=False,
            ):
                ok = rf_watchdog.ha_push(
                    "sensor.rfdeck/../../secret?x=1#frag",
                    "LIVE",
                    {"deck": "test-unit", "cycle": 1},
                )
                self.assertTrue(ok)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

        self.assertEqual(len(_CaptureHandler.received), 1)
        req = _CaptureHandler.received[0]
        self.assertEqual(
            req["path"],
            "/ha/api/states/sensor.rfdeck%2F..%2F..%2Fsecret%3Fx%3D1%23frag",
        )
        self.assertEqual(req["authorization"], f"Bearer {self.token}")
        self.assertEqual(req["body"], {"state": "LIVE", "attributes": {"deck": "test-unit", "cycle": 1}})

    def test_loopback_http_ipv6_tunnel_allowed(self):
        try:
            httpd = _IPv6HTTPServer(("::1", 0), _CaptureHandler)
        except OSError:
            self.skipTest("IPv6 loopback not available in test environment")
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.dict(
                os.environ,
                {"DECK_HA_URL": f"http://[::1]:{port}"},
                clear=False,
            ):
                ok = rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "v6"})
                self.assertTrue(ok)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

        self.assertEqual(len(_CaptureHandler.received), 1)
        self.assertEqual(_CaptureHandler.received[0]["path"], "/api/states/sensor.rfdeck_link")

    def test_https_strict_tls_verification_and_custom_ca(self):
        ca_cert, srv_cert, srv_key = _generate_test_certs(self.tmpdir, san_value="IP:127.0.0.1")

        httpd = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        port = httpd.server_address[1]
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(certfile=srv_cert, keyfile=srv_key)
        httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Without DECK_HA_CA_FILE, private CA must be rejected (strict verification)
            env = {"DECK_HA_URL": f"https://127.0.0.1:{port}"}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("DECK_HA_CA_FILE", None)
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"cycle": 1}))
            self.assertEqual(len(_CaptureHandler.received), 0)

            # 2. With DECK_HA_CA_FILE pointing to the private CA, HTTPS push succeeds
            with mock.patch.dict(
                os.environ,
                {"DECK_HA_URL": f"https://127.0.0.1:{port}", "DECK_HA_CA_FILE": ca_cert},
                clear=False,
            ):
                self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"cycle": 2}))
            self.assertEqual(len(_CaptureHandler.received), 1)
            self.assertEqual(_CaptureHandler.received[0]["authorization"], f"Bearer {self.token}")
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

    def test_https_rejects_hostname_mismatch(self):
        ca_cert, srv_cert, srv_key = _generate_test_certs(self.tmpdir, san_value="DNS:other.example.com")

        httpd = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        port = httpd.server_address[1]
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(certfile=srv_cert, keyfile=srv_key)
        httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.dict(
                os.environ,
                {"DECK_HA_URL": f"https://127.0.0.1:{port}", "DECK_HA_CA_FILE": ca_cert},
                clear=False,
            ):
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"cycle": 3}))
            self.assertEqual(len(_CaptureHandler.received), 0)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

    def test_wire_capture_never_sends_cleartext_bearer_token(self):
        # 1. Default (no DECK_HA_URL): no connection, no cleartext token
        ok, raw = self._run_wire_capture({"DECK_HA_URL": None})
        self.assertFalse(ok)
        self.assertNotIn(b"Authorization: Bearer ", raw)
        self.assertEqual(raw, b"")

        # 2. Legacy hardcoded non-loopback HTTP URL: rejected before connect
        rf_watchdog._HA_WARNED.clear()
        ok, raw = self._run_wire_capture({"DECK_HA_URL": "http://172.20.10.8:8123"})
        self.assertFalse(ok)
        self.assertNotIn(b"Authorization: Bearer ", raw)
        self.assertEqual(raw, b"")

        # 3. Remote HTTPS URL: TLS ClientHello only, never cleartext Authorization header
        rf_watchdog._HA_WARNED.clear()
        ok, raw = self._run_wire_capture({"DECK_HA_URL": "https://172.20.10.8:8123"})
        self.assertFalse(ok)
        self.assertNotIn(b"Authorization: Bearer ", raw)
        self.assertTrue(raw.startswith(b"\x16\x03"), f"expected TLS ClientHello, got {raw[:16]!r}")


if __name__ == "__main__":
    unittest.main()
