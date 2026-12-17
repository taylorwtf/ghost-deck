#!/usr/bin/env python3
"""Regression tests for /ws Origin validation, connection limits, and RFC 6455 close handling."""

import base64
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    conn.close()


def _read_http_head(sock, timeout=3.0):
    sock.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    if b"\r\n\r\n" in buf:
        head, rest = buf.split(b"\r\n\r\n", 1)
        return head, rest
    return buf, b""


def _read_ws_frame(sock, initial=b"", timeout=3.5):
    """Read a single unmasked server->client RFC 6455 WebSocket frame."""
    sock.settimeout(timeout)
    buf = bytearray(initial)

    def _ensure(n):
        while len(buf) < n:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("socket closed before frame complete")
            buf.extend(chunk)

    _ensure(2)
    opcode = buf[0] & 0x0F
    length = buf[1] & 0x7F
    idx = 2
    if length == 126:
        _ensure(4)
        length = int.from_bytes(buf[2:4], "big")
        idx = 4
    elif length == 127:
        _ensure(10)
        length = int.from_bytes(buf[2:10], "big")
        idx = 10
    _ensure(idx + length)
    payload = bytes(buf[idx : idx + length])
    remaining = bytes(buf[idx + length :])
    return opcode, payload, remaining


def _make_masked_frame(opcode, payload=b""):
    mask = b"\x12\x34\x56\x78"
    b0 = 0x80 | (opcode & 0x0F)
    n = len(payload)
    assert n < 126
    b1 = 0x80 | n
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes([b0, b1]) + mask + masked


class TestOriginNormalization(unittest.TestCase):
    def test_normalize_origin_valid_cases(self):
        self.assertEqual(deck_server._normalize_origin("http://127.0.0.1"), ("http", "127.0.0.1", 80))
        self.assertEqual(deck_server._normalize_origin("http://127.0.0.1:80"), ("http", "127.0.0.1", 80))
        self.assertEqual(deck_server._normalize_origin("https://Deck.Local"), ("https", "deck.local", 443))
        self.assertEqual(deck_server._normalize_origin("HTTPS://DECK.LOCAL:443"), ("https", "deck.local", 443))
        self.assertEqual(deck_server._normalize_origin("http://[::1]:8400"), ("http", "::1", 8400))
        self.assertEqual(deck_server._normalize_origin("https://[::1]"), ("https", "::1", 443))

    def test_normalize_origin_invalid_cases(self):
        for bad in (
            None,
            "",
            "   ",
            "null",
            "NULL",
            "ftp://127.0.0.1:8400",
            "ws://127.0.0.1:8400",
            "http://user@127.0.0.1:8400",
            "http://127.0.0.1:8400/extra",
            "http://127.0.0.1:8400?a=1",
            "http://127.0.0.1:8400#frag",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:abc",
        ):
            self.assertIsNone(deck_server._normalize_origin(bad), f"Expected None for {bad!r}")


class TestWebSocketSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "ws-test-high-entropy-token-0123456789"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_ws_sem = deck_server._WS_SEM
        self._orig_allowed_origins = os.environ.get("DECK_ALLOWED_ORIGINS")

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server._WS_SEM = threading.BoundedSemaphore(deck_server.WS_MAX_CONNECTIONS)
        os.environ.pop("DECK_ALLOWED_ORIGINS", None)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server._WS_SEM = self._orig_ws_sem
        if self._orig_allowed_origins is not None:
            os.environ["DECK_ALLOWED_ORIGINS"] = self._orig_allowed_origins
        else:
            os.environ.pop("DECK_ALLOWED_ORIGINS", None)

    def _open_ws(self, origin=None, host=None, token=None, include_key=True):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        path = "/ws" if token is None else f"/ws?token={token}"
        host_hdr = host if host is not None else f"127.0.0.1:{self.port}"
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
        ]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        if include_key:
            lines.append("Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==")
            lines.append("Sec-WebSocket-Version: 13")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        sock.sendall(raw)
        head, rest = _read_http_head(sock)
        return sock, head, rest

    def test_untrusted_origin_rejected_with_403_unauthenticated(self):
        """Exact verification handshake from task spec must return 403 instead of 101."""
        sock, head, _ = self._open_ws(origin="https://test-marker.invalid", token=None)
        try:
            self.assertTrue(
                head.startswith(b"HTTP/1.0 403") or head.startswith(b"HTTP/1.1 403"),
                f"Expected 403, got: {head!r}",
            )
        finally:
            sock.close()

    def test_untrusted_origin_rejected_with_403_authenticated(self):
        for bad_origin in (
            "https://test-marker.invalid",
            "http://evil.example",
            "null",
            f"ftp://127.0.0.1:{self.port}",
            f"http://127.0.0.1:{self.port + 1}",
            f"http://127.0.0.1:{self.port}/path",
        ):
            sock, head, _ = self._open_ws(origin=bad_origin, token=self.token)
            try:
                self.assertTrue(
                    head.startswith(b"HTTP/1.0 403") or head.startswith(b"HTTP/1.1 403"),
                    f"Expected 403 for origin={bad_origin!r}, got: {head!r}",
                )
            finally:
                sock.close()

    def test_missing_origin_on_authenticated_ws_rejected_with_403(self):
        sock, head, _ = self._open_ws(origin=None, token=self.token)
        try:
            self.assertTrue(
                head.startswith(b"HTTP/1.0 403") or head.startswith(b"HTTP/1.1 403"),
                f"Expected 403 for missing Origin, got: {head!r}",
            )
        finally:
            sock.close()

    def test_matching_local_origin_accepted_with_101(self):
        for good_origin in (
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
            f"HTTP://LOCALHOST:{self.port}",
        ):
            sock, head, rest = self._open_ws(origin=good_origin, token=self.token)
            try:
                self.assertTrue(
                    head.startswith(b"HTTP/1.0 101") or head.startswith(b"HTTP/1.1 101"),
                    f"Expected 101 for origin={good_origin!r}, got: {head!r}",
                )
                opcode, payload, _ = _read_ws_frame(sock, initial=rest)
                self.assertEqual(opcode, 1)
                data = json.loads(payload.decode("utf-8"))
                self.assertIsInstance(data, dict)
            finally:
                sock.close()

    def test_allowed_origins_env_override_accepts_proxy_origin(self):
        os.environ["DECK_ALLOWED_ORIGINS"] = "https://deck.proxy.example, http://192.168.1.50:8400"
        sock, head, rest = self._open_ws(origin="https://deck.proxy.example:443", token=self.token)
        try:
            self.assertTrue(
                head.startswith(b"HTTP/1.0 101") or head.startswith(b"HTTP/1.1 101"),
                f"Expected 101 for proxy origin, got: {head!r}",
            )
            opcode, _, _ = _read_ws_frame(sock, initial=rest)
            self.assertEqual(opcode, 1)
        finally:
            sock.close()

    def test_connection_cap_returns_503_and_recovers_after_close(self):
        deck_server._WS_SEM = threading.BoundedSemaphore(2)
        open_socks = []
        try:
            for _ in range(2):
                sock, head, rest = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
                open_socks.append(sock)
                self.assertTrue(
                    head.startswith(b"HTTP/1.0 101") or head.startswith(b"HTTP/1.1 101"),
                    f"Expected 101 within cap, got: {head!r}",
                )
                _read_ws_frame(sock, initial=rest)

            # Third concurrent connection must be rejected with 503
            sock3, head3, _ = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
            try:
                self.assertTrue(
                    head3.startswith(b"HTTP/1.0 503") or head3.startswith(b"HTTP/1.1 503"),
                    f"Expected 503 at cap, got: {head3!r}",
                )
            finally:
                sock3.close()

            # Close one active connection cleanly and verify slot is freed
            closed = open_socks.pop()
            closed.sendall(_make_masked_frame(8, b""))
            closed.close()

            # Wait briefly for server handler thread to release the semaphore
            deadline = time.time() + 2.0
            got_101 = False
            while time.time() < deadline:
                sock4, head4, rest4 = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
                if head4.startswith(b"HTTP/1.0 101") or head4.startswith(b"HTTP/1.1 101"):
                    open_socks.append(sock4)
                    _read_ws_frame(sock4, initial=rest4)
                    got_101 = True
                    break
                sock4.close()
                time.sleep(0.05)
            self.assertTrue(got_101, "Expected 101 after freeing a WebSocket slot")
        finally:
            for s in open_socks:
                try:
                    s.close()
                except Exception:
                    pass

    def test_rfc6455_close_frame_terminates_connection_and_frees_slot(self):
        deck_server._WS_SEM = threading.BoundedSemaphore(1)
        sock, head, rest = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
        try:
            self.assertTrue(head.startswith(b"HTTP/1.0 101") or head.startswith(b"HTTP/1.1 101"))
            opcode, _, rest = _read_ws_frame(sock, initial=rest)
            self.assertEqual(opcode, 1)

            # Send masked empty close frame: byte0=0x88 (opcode 8), byte1=0x80 ((byte1 & 0x0f) == 0 != 8)
            sock.sendall(_make_masked_frame(8, b""))

            # Server should reply with close frame (opcode 8) and close socket promptly
            close_op, _, _ = _read_ws_frame(sock, initial=rest, timeout=1.5)
            self.assertEqual(close_op, 8)
            sock.settimeout(1.5)
            eof = sock.recv(1024)
            self.assertEqual(eof, b"")
        finally:
            sock.close()

        # Verify the single slot is immediately available again
        sock2, head2, _ = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
        try:
            self.assertTrue(
                head2.startswith(b"HTTP/1.0 101") or head2.startswith(b"HTTP/1.1 101"),
                f"Expected 101 after close frame freed slot, got: {head2!r}",
            )
        finally:
            sock2.close()

    def test_eight_byte_text_frame_does_not_falsely_close_connection(self):
        """A masked 8-byte text frame has (data[1] & 0x0f) == 8 and must NOT close the connection."""
        sock, head, rest = self._open_ws(origin=f"http://127.0.0.1:{self.port}", token=self.token)
        try:
            self.assertTrue(head.startswith(b"HTTP/1.0 101") or head.startswith(b"HTTP/1.1 101"))
            opcode1, _, rest = _read_ws_frame(sock, initial=rest)
            self.assertEqual(opcode1, 1)

            # byte0=0x81 (text), byte1=0x88 (masked, len=8 -> lower nibble is 8)
            sock.sendall(_make_masked_frame(1, b"12345678"))

            # Server should stay open and push the next text frame
            opcode2, payload2, _ = _read_ws_frame(sock, initial=rest, timeout=3.0)
            self.assertEqual(opcode2, 1)
            self.assertIsInstance(json.loads(payload2.decode("utf-8")), dict)
        finally:
            sock.close()


if __name__ == "__main__":
    unittest.main()
