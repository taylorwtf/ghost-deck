#!/usr/bin/env python3
"""Unit and integration tests for native TLS listener, Secure cookies, HTTPS HA transport, and verified map JS."""

import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _generate_test_pki(tmpdir):
    """Generate a self-signed test CA and a server cert with SAN IP:127.0.0.1, DNS:localhost."""
    ca_key = os.path.join(tmpdir, "ca.key")
    ca_cert = os.path.join(tmpdir, "ca.crt")
    srv_key = os.path.join(tmpdir, "server.key")
    srv_csr = os.path.join(tmpdir, "server.csr")
    srv_cert = os.path.join(tmpdir, "server.crt")
    ext_file = os.path.join(tmpdir, "server.ext")

    with open(ext_file, "w", encoding="utf-8") as fh:
        fh.write(
            "basicConstraints=CA:FALSE\n"
            "keyUsage=digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectAltName=IP:127.0.0.1,DNS:localhost\n"
        )

    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", ca_key, "-out", ca_cert, "-days", "2",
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
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", srv_csr,
            "-CA", ca_cert, "-CAkey", ca_key, "-CAcreateserial",
            "-out", srv_cert, "-days", "2", "-extfile", ext_file,
        ],
        check=True,
        capture_output=True,
    )
    return ca_cert, srv_cert, srv_key


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockHAHandler(BaseHTTPRequestHandler):
    recorded_requests = []
    map_js_payload = b"/* verified remote map bundle */\nwindow.__AMAP_REMOTE__ = true;\n"

    def log_message(self, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        MockHAHandler.recorded_requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        if self.path == "/local/apartment-map/apartment-map.js":
            payload = MockHAHandler.map_js_payload
            ctype = "text/javascript"
        else:
            payload = json.dumps([{"entity_id": "light.deck", "state": "on"}]).encode("utf-8")
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


class TestTLSAndHTTPSTransport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pki_dir = tempfile.mkdtemp(prefix="ghost_deck_pki_")
        cls.ca_cert, cls.srv_cert, cls.srv_key = _generate_test_pki(cls.pki_dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.pki_dir, ignore_errors=True)

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_tls_test_")
        self.ha_token_file = os.path.join(self.tmpdir, "ha_token")
        self.ha_token = "SECRET_HA_BEARER_TOKEN_TLS_TEST"
        with open(self.ha_token_file, "w", encoding="utf-8") as fh:
            fh.write(self.ha_token + "\n")

        self.deck_token = "test-deck-token-tls-0123456789abcdef"
        self.deck_token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.deck_token_file, "w", encoding="utf-8") as fh:
            fh.write(self.deck_token + "\n")
        os.chmod(self.deck_token_file, 0o600)

        self._orig_ha_url = deck_server.HA_URL
        self._orig_ha_token_file = deck_server.HA_TOKEN_FILE
        self._orig_map_core = deck_server.MAP_CORE
        self._orig_auth_token = deck_server.AUTH_TOKEN
        self._orig_deck_token_file = deck_server.DECK_TOKEN_FILE
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "DECK_BIND_HOST",
                "DECK_TLS_CERT",
                "DECK_TLS_KEY",
                "DECK_ALLOW_INSECURE_HTTP",
                "DECK_HA_URL",
                "DECK_ALLOW_INSECURE_HA_HTTP",
                "HA_CA_BUNDLE",
                "DECK_MAP_JS_SHA256",
            )
        }
        for k in self._env_backup:
            os.environ.pop(k, None)

        deck_server.HA_TOKEN_FILE = self.ha_token_file
        deck_server.AUTH_TOKEN = self.deck_token
        deck_server.DECK_TOKEN_FILE = self.deck_token_file
        MockHAHandler.recorded_requests.clear()

    def tearDown(self):
        deck_server.HA_URL = self._orig_ha_url
        deck_server.HA_TOKEN_FILE = self._orig_ha_token_file
        deck_server.MAP_CORE = self._orig_map_core
        deck_server.AUTH_TOKEN = self._orig_auth_token
        deck_server.DECK_TOKEN_FILE = self._orig_deck_token_file
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- Requirement 1 & 2: TLS context & non-loopback fail-closed ---

    def test_build_tls_context_enforces_tls12_and_rejects_partial_config(self):
        ctx = deck_server.build_tls_context(
            cert_file=self.srv_cert, key_file=self.srv_key, bind_host="0.0.0.0"
        )
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

        with self.assertRaises(RuntimeError):
            deck_server.build_tls_context(cert_file=self.srv_cert, key_file="", bind_host="127.0.0.1")
        with self.assertRaises(RuntimeError):
            deck_server.build_tls_context(cert_file="", key_file=self.srv_key, bind_host="127.0.0.1")
        with self.assertRaises(RuntimeError):
            deck_server.build_tls_context(cert_file="", key_file="", bind_host="0.0.0.0")

        # Loopback works without TLS
        self.assertIsNone(
            deck_server.build_tls_context(cert_file="", key_file="", bind_host="127.0.0.1")
        )
        # Explicit break-glass allows non-loopback without TLS
        self.assertIsNone(
            deck_server.build_tls_context(
                cert_file="", key_file="", bind_host="0.0.0.0", allow_insecure_http=True
            )
        )

    def test_subprocess_non_loopback_without_tls_exits_nonzero_before_binding(self):
        port = _pick_free_port()
        env = dict(os.environ)
        env["DECK_BIND_HOST"] = "0.0.0.0"
        env["DECK_PORT"] = str(port)
        env["DECK_AUTH_TOKEN"] = self.deck_token
        env.pop("DECK_TLS_CERT", None)
        env.pop("DECK_TLS_KEY", None)
        env.pop("DECK_ALLOW_INSECURE_HTTP", None)

        proc = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_server.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("TLS INIT FAILED", proc.stderr)
        self.assertNotIn("LISTENING", proc.stdout)

    def test_subprocess_https_serves_tls_and_sets_secure_cookies(self):
        port = _pick_free_port()
        env = dict(os.environ)
        env["DECK_BIND_HOST"] = "127.0.0.1"
        env["DECK_PORT"] = str(port)
        env["DECK_AUTH_TOKEN"] = self.deck_token
        env["DECK_TLS_CERT"] = self.srv_cert
        env["DECK_TLS_KEY"] = self.srv_key

        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(DECK_DIR, "deck_server.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait for server to listen
            deadline = time.time() + 10
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"deck_server exited prematurely ({proc.returncode}): {out}\n{err}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.1)
            self.assertTrue(ready, "HTTPS deck_server did not start listening in time")

            # Plaintext HTTP request must fail against TLS listener
            plain_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                with self.assertRaises((http.client.HTTPException, OSError)):
                    plain_conn.request("GET", "/api/logs", headers={"Authorization": f"Bearer {self.deck_token}"})
                    plain_conn.getresponse()
            finally:
                plain_conn.close()

            # Verified HTTPS requests succeed and set Secure on deck_token cookies
            client_ctx = ssl.create_default_context(cafile=self.ca_cert)
            https_conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=client_ctx)
            try:
                # 1. GET / sets Secure cookie
                https_conn.request("GET", "/")
                resp = https_conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
                cookie_index = resp.getheader("Set-Cookie") or ""
                self.assertIn(f"deck_token={self.deck_token}", cookie_index)
                self.assertIn("Secure", cookie_index)

                # 2. GET /map sets Secure cookie
                https_conn.request("GET", "/map", headers={"Authorization": f"Bearer {self.deck_token}"})
                resp = https_conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 302)
                cookie_map = resp.getheader("Set-Cookie") or ""
                self.assertIn(f"deck_token={self.deck_token}", cookie_map)
                self.assertIn("Secure", cookie_map)

                # 3. GET /map/?kiosk=1 sets Secure cookie
                https_conn.request("GET", "/map/?kiosk=1", headers={"Authorization": f"Bearer {self.deck_token}"})
                resp = https_conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
                cookie_map_html = resp.getheader("Set-Cookie") or ""
                self.assertIn(f"deck_token={self.deck_token}", cookie_map_html)
                self.assertIn("Secure", cookie_map_html)

                # 4. Authenticated API over HTTPS works
                https_conn.request("GET", "/api/logs", headers={"Authorization": f"Bearer {self.deck_token}"})
                resp = https_conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertIn("lines", data)
            finally:
                https_conn.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_loopback_http_cookie_omits_secure_attribute(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
                cookie = resp.getheader("Set-Cookie") or ""
                self.assertIn(f"deck_token={self.deck_token}", cookie)
                self.assertNotIn("Secure", cookie)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    # --- Requirement 4: HA_URL defaults to HTTPS, configurable via DECK_HA_URL, rejects plaintext HTTP ---

    def test_default_ha_url_is_https(self):
        self.assertTrue(deck_server.DEFAULT_HA_URL.startswith("https://"))
        self.assertTrue(self._orig_ha_url.startswith("https://"))

    def test_deck_ha_url_env_configures_ha_url(self):
        env = dict(os.environ)
        env["DECK_HA_URL"] = "https://ha.lan.example:8123"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); import deck_server; print(deck_server.HA_URL)",
                DECK_DIR,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(proc.stdout.strip(), "https://ha.lan.example:8123")

    def test_ha_proxy_refuses_plaintext_http_and_never_sends_token(self):
        mock_http_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        ha_thread = threading.Thread(target=mock_http_ha.serve_forever, daemon=True)
        ha_thread.start()
        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{mock_http_ha.server_port}"
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/ham/api/states", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 502)
                self.assertFalse(body.get("ok"))
                self.assertIn("https://", body.get("err", "").lower())
                # Crucial: bearer token must NEVER have been transmitted over plaintext HTTP
                self.assertEqual(len(MockHAHandler.recorded_requests), 0)
            finally:
                conn.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_http_ha.shutdown()
            mock_http_ha.server_close()

    def test_ha_proxy_uses_https_and_verifies_ca_bundle(self):
        mock_https_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        ha_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ha_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        ha_tls.load_cert_chain(certfile=self.srv_cert, keyfile=self.srv_key)
        mock_https_ha.socket = ha_tls.wrap_socket(mock_https_ha.socket, server_side=True)
        ha_thread = threading.Thread(target=mock_https_ha.serve_forever, daemon=True)
        ha_thread.start()

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()
        try:
            deck_server.HA_URL = f"https://127.0.0.1:{mock_https_ha.server_port}"

            # Without HA_CA_BUNDLE, self-signed cert must be rejected (certificate verification enabled)
            os.environ.pop("HA_CA_BUNDLE", None)
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/ham/api/states", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 502)
                self.assertEqual(len(MockHAHandler.recorded_requests), 0)
            finally:
                conn.close()

            # With HA_CA_BUNDLE pointing to test CA, HTTPS succeeds and sends bearer token
            os.environ["HA_CA_BUNDLE"] = self.ca_cert
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/ham/api/states", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(data[0]["entity_id"], "light.deck")
                self.assertEqual(len(MockHAHandler.recorded_requests), 1)
                self.assertEqual(
                    MockHAHandler.recorded_requests[0]["authorization"],
                    f"Bearer {self.ha_token}",
                )
            finally:
                conn.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_https_ha.shutdown()
            mock_https_ha.server_close()

    # --- Requirement 5: /map/apartment-map.js fails closed or requires HTTPS + SHA-256 ---

    def test_map_js_missing_local_bundle_fails_closed_without_remote_http_fetch(self):
        mock_http_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        ha_thread = threading.Thread(target=mock_http_ha.serve_forever, daemon=True)
        ha_thread.start()
        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{mock_http_ha.server_port}"
            deck_server.MAP_CORE = os.path.join(self.tmpdir, "missing_amap_es56.js")

            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/map/apartment-map.js", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 503)
                self.assertEqual(len(MockHAHandler.recorded_requests), 0)
            finally:
                conn.close()

            # Even with DECK_MAP_JS_SHA256 set, plaintext HTTP HA_URL must be rejected
            os.environ["DECK_MAP_JS_SHA256"] = hashlib.sha256(MockHAHandler.map_js_payload).hexdigest()
            os.environ["DECK_ALLOW_INSECURE_HA_HTTP"] = "1"
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/map/apartment-map.js", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 502)
                self.assertEqual(len(MockHAHandler.recorded_requests), 0)
            finally:
                conn.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_http_ha.shutdown()
            mock_http_ha.server_close()

    def test_map_js_verified_https_fallback_checks_sha256(self):
        mock_https_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        ha_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ha_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        ha_tls.load_cert_chain(certfile=self.srv_cert, keyfile=self.srv_key)
        mock_https_ha.socket = ha_tls.wrap_socket(mock_https_ha.socket, server_side=True)
        ha_thread = threading.Thread(target=mock_https_ha.serve_forever, daemon=True)
        ha_thread.start()

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()
        try:
            deck_server.HA_URL = f"https://127.0.0.1:{mock_https_ha.server_port}"
            deck_server.MAP_CORE = os.path.join(self.tmpdir, "missing_amap_es56.js")
            os.environ["HA_CA_BUNDLE"] = self.ca_cert

            # Mismatched SHA-256 must fail closed with 502
            os.environ["DECK_MAP_JS_SHA256"] = "0" * 64
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/map/apartment-map.js", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 502)
            finally:
                conn.close()

            # Matching SHA-256 over verified HTTPS succeeds with 200
            os.environ["DECK_MAP_JS_SHA256"] = hashlib.sha256(MockHAHandler.map_js_payload).hexdigest()
            conn = http.client.HTTPConnection("127.0.0.1", deck_srv.server_port, timeout=5)
            try:
                conn.request("GET", "/map/apartment-map.js", headers={"X-Deck-Token": self.deck_token})
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body, MockHAHandler.map_js_payload)
            finally:
                conn.close()
        finally:
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_https_ha.shutdown()
            mock_https_ha.server_close()


if __name__ == "__main__":
    unittest.main()
