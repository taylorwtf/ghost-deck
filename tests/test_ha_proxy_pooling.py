#!/usr/bin/env python3
"""Tests for HA proxy TCP keep-alive connection pooling, token caching, and socket recovery."""

import builtins
import http.client
import json
import os
import shutil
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


class CountingHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tcp_connections = 0
        self.active_sockets = []
        self._lock = threading.Lock()

    def get_request(self):
        sock, addr = super().get_request()
        with self._lock:
            self.tcp_connections += 1
            self.active_sockets.append(sock)
        return sock, addr

    def close_accepted_sockets(self):
        with self._lock:
            socks = list(self.active_sockets)
            self.active_sockets.clear()
        for s in socks:
            try:
                s.shutdown(2)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


def make_keepalive_handler(tag="A", status_override=None):
    recorded = []
    lock = threading.Lock()

    class KeepAliveHAHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _handle(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            with lock:
                recorded.append(
                    {
                        "tag": tag,
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
            code = status_override if status_override is not None else 200
            payload = json.dumps({"ok": code < 400, "tag": tag, "path": self.path}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

    return KeepAliveHAHandler, recorded


class TestHAProxyPooling(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pool_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        self.token_v1 = "POOL_TEST_TOKEN_V1"
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(self.token_v1 + "\n")

        self.orig_token_file = deck_server.HA_TOKEN_FILE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        self.deck_token = "test-deck-token-pool-001"
        deck_server.AUTH_TOKEN = self.deck_token
        deck_server._HA_POOL.close_all()

        handler_cls, self.recorded = make_keepalive_handler(tag="A")
        self.mock_ha = CountingHTTPServer(("127.0.0.1", 0), handler_cls)
        threading.Thread(target=self.mock_ha.serve_forever, daemon=True).start()

        deck_server.HA_TOKEN_FILE = self.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{self.mock_ha.server_port}"

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        threading.Thread(target=self.deck_srv.serve_forever, daemon=True).start()

    def tearDown(self):
        deck_server._HA_POOL.close_all()
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.mock_ha.close_accepted_sockets()
        self.mock_ha.shutdown()
        self.mock_ha.server_close()

        deck_server.HA_TOKEN_FILE = self.orig_token_file
        deck_server.HA_URL = self.orig_ha_url
        deck_server.AUTH_TOKEN = self.orig_auth_token
        if self.orig_kiosk_token is None:
            os.environ.pop("DECK_KIOSK_TOKEN", None)
        else:
            os.environ["DECK_KIOSK_TOKEN"] = self.orig_kiosk_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.deck_srv.server_port, timeout=5)
        headers = {"X-Deck-Token": self.deck_token}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_ten_sequential_requests_reuse_single_tcp_connection(self):
        """Regression guard: 10 sequential /ham/* calls must open at most 1 upstream TCP connection."""
        for i in range(10):
            if i % 2 == 0:
                status, body = self._req("GET", f"/ham/api/states?i={i}")
            else:
                status, body = self._req(
                    "POST",
                    "/ham/api/services/light/turn_off",
                    body=json.dumps({"entity_id": ["light.kitchen_ki1"]}).encode("utf-8"),
                )
            self.assertEqual(status, 200, f"Request {i} failed: {body}")

        self.assertEqual(len(self.recorded), 10)
        self.assertLessEqual(
            self.mock_ha.tcp_connections,
            1,
            f"Expected <= 1 upstream TCP connection for 10 sequential requests, got {self.mock_ha.tcp_connections}",
        )

    def test_token_cached_and_reloads_on_rotation_and_path_change(self):
        orig_open = builtins.open
        opens = [0]

        def counting_open(file, *args, **kwargs):
            if str(file) == self.token_file:
                opens[0] += 1
            return orig_open(file, *args, **kwargs)

        builtins.open = counting_open
        try:
            for _ in range(5):
                status, _ = self._req("GET", "/ham/api/states")
                self.assertEqual(status, 200)
            self.assertEqual(opens[0], 1, f"Expected 1 token file open across 5 requests, got {opens[0]}")
            self.assertEqual(self.recorded[-1]["authorization"], f"Bearer {self.token_v1}")

            # Rotate token in place with updated mtime/size
            token_v2 = "POOL_TEST_TOKEN_V2_ROTATED"
            with orig_open(self.token_file, "w", encoding="utf-8") as f:
                f.write(token_v2 + "\n")
            st = os.stat(self.token_file)
            os.utime(self.token_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

            status, _ = self._req("GET", "/ham/api/states")
            self.assertEqual(status, 200)
            self.assertEqual(opens[0], 2, "Rotated token file should be re-read once")
            self.assertEqual(self.recorded[-1]["authorization"], f"Bearer {token_v2}")

            # Subsequent request uses newly cached token without re-reading
            status, _ = self._req("GET", "/ham/api/states")
            self.assertEqual(status, 200)
            self.assertEqual(opens[0], 2)
        finally:
            builtins.open = orig_open

        # Monkey-patch HA_TOKEN_FILE to a second path -> reloads immediately
        token_file_2 = os.path.join(self.tmpdir, "ha_token_alt")
        token_v3 = "ALT_PATH_TOKEN_V3"
        with open(token_file_2, "w", encoding="utf-8") as f:
            f.write(token_v3 + "\n")
        deck_server.HA_TOKEN_FILE = token_file_2

        status, _ = self._req("GET", "/ham/api/states")
        self.assertEqual(status, 200)
        self.assertEqual(self.recorded[-1]["authorization"], f"Bearer {token_v3}")

    def test_recovers_from_upstream_closed_keepalive_socket(self):
        status, body = self._req("GET", "/ham/api/states")
        self.assertEqual(status, 200)
        self.assertEqual(self.mock_ha.tcp_connections, 1)

        # Simulate upstream closing the idle keep-alive socket
        self.mock_ha.close_accepted_sockets()
        time.sleep(0.05)

        # Next request must evict the dead socket, retry once on a fresh socket, and succeed
        status, body = self._req("POST", "/ham/api/services/light/turn_off", body=b'{"entity_id":["light.a"]}')
        self.assertEqual(status, 200, f"Expected 200 after retry on closed socket, got {status}: {body}")
        self.assertEqual(self.mock_ha.tcp_connections, 2)
        self.assertEqual(len(self.recorded), 2)

    def test_runtime_ha_url_reassignment_routes_to_new_host(self):
        status, body = self._req("GET", "/ham/api/states")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["tag"], "A")

        handler_b, recorded_b = make_keepalive_handler(tag="B")
        mock_ha_b = CountingHTTPServer(("127.0.0.1", 0), handler_b)
        threading.Thread(target=mock_ha_b.serve_forever, daemon=True).start()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{mock_ha_b.server_port}"
            status, body = self._req("GET", "/ham/api/states")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["tag"], "B")
            self.assertEqual(len(recorded_b), 1)
        finally:
            mock_ha_b.close_accepted_sockets()
            mock_ha_b.shutdown()
            mock_ha_b.server_close()

    def test_upstream_error_status_passthrough_and_502_on_unreachable(self):
        handler_404, _ = make_keepalive_handler(tag="ERR", status_override=404)
        mock_404 = CountingHTTPServer(("127.0.0.1", 0), handler_404)
        threading.Thread(target=mock_404.serve_forever, daemon=True).start()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{mock_404.server_port}"
            status, _ = self._req("GET", "/ham/api/states/light.missing")
            self.assertEqual(status, 404)
        finally:
            mock_404.close_accepted_sockets()
            mock_404.shutdown()
            mock_404.server_close()

        # Closed port -> 502
        deck_server.HA_URL = f"http://127.0.0.1:{mock_404.server_port}"
        status, _ = self._req("GET", "/ham/api/states")
        self.assertEqual(status, 502)


if __name__ == "__main__":
    unittest.main()
