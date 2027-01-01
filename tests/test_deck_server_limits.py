#!/usr/bin/env python3
"""Unit and integration tests for HTTP server socket timeouts and bounded concurrency."""

import base64
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    conn.close()


def _ws_connect(port, token):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET /ws HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"Cookie: deck_token={token}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode("utf-8"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("WS handshake closed prematurely")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if b"101 " not in head.split(b"\r\n", 1)[0]:
        raise RuntimeError(f"WS upgrade failed: {head!r}")
    return sock, bytearray(rest)


def _ws_recv_frame(sock, buf, timeout=3.0):
    sock.settimeout(timeout)

    def _read_exact(n):
        while len(buf) < n:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("WS connection closed")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    b0, b1 = _read_exact(2)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(8))[0]
    payload = _read_exact(length)
    return b0 & 0x0F, payload


def _read_full_http_response(sock, timeout=3.0):
    sock.settimeout(timeout)
    chunks = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


class TestConfigHelpers(unittest.TestCase):
    def test_get_request_timeout_defaults_and_validation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_HTTP_TIMEOUT", None)
            self.assertEqual(deck_server.get_request_timeout(), deck_server.DEFAULT_REQUEST_TIMEOUT)

        for valid, expected in [("0.5", 0.5), ("30", 30.0), (" 7.25 ", 7.25)]:
            with mock.patch.dict(os.environ, {"DECK_HTTP_TIMEOUT": valid}, clear=False):
                self.assertEqual(deck_server.get_request_timeout(), expected)

        for invalid in ["", "abc", "0", "-1", "-0.1", "nan", "inf", "-inf"]:
            with mock.patch.dict(os.environ, {"DECK_HTTP_TIMEOUT": invalid}, clear=False):
                self.assertEqual(
                    deck_server.get_request_timeout(),
                    deck_server.DEFAULT_REQUEST_TIMEOUT,
                    f"expected fallback for {invalid!r}",
                )

    def test_get_max_concurrent_requests_defaults_and_validation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_MAX_CONCURRENT_REQUESTS", None)
            self.assertEqual(
                deck_server.get_max_concurrent_requests(),
                deck_server.DEFAULT_MAX_CONCURRENT_REQUESTS,
            )

        for valid, expected in [("1", 1), ("16", 16), (" 64 ", 64)]:
            with mock.patch.dict(os.environ, {"DECK_MAX_CONCURRENT_REQUESTS": valid}, clear=False):
                self.assertEqual(deck_server.get_max_concurrent_requests(), expected)

        for invalid in ["", "abc", "0", "-5", "3.5"]:
            with mock.patch.dict(os.environ, {"DECK_MAX_CONCURRENT_REQUESTS": invalid}, clear=False):
                self.assertEqual(
                    deck_server.get_max_concurrent_requests(),
                    deck_server.DEFAULT_MAX_CONCURRENT_REQUESTS,
                    f"expected fallback for {invalid!r}",
                )

    def test_bounded_server_defaults_and_validation(self):
        with mock.patch.dict(os.environ, {"DECK_MAX_CONCURRENT_REQUESTS": "12"}, clear=False):
            srv = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
            try:
                self.assertEqual(srv.request_queue_size, 16)
                self.assertEqual(srv.max_workers, 12)
            finally:
                srv.server_close()

        for bad in (0, -3, 1.5, True, "4"):
            with self.assertRaises(ValueError):
                deck_server.BoundedThreadingHTTPServer(
                    ("127.0.0.1", 0),
                    deck_server.H,
                    bind_and_activate=False,
                    max_workers=bad,
                )

    def test_get_max_ws_clients_defaults_and_validation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_MAX_WS_CLIENTS", None)
            self.assertEqual(
                deck_server.get_max_ws_clients(),
                deck_server.DEFAULT_MAX_WS_CLIENTS,
            )

        for valid, expected in [("1", 1), ("16", 16), (" 64 ", 64)]:
            with mock.patch.dict(os.environ, {"DECK_MAX_WS_CLIENTS": valid}, clear=False):
                self.assertEqual(deck_server.get_max_ws_clients(), expected)

        for invalid in ["", "abc", "0", "-5", "3.5"]:
            with mock.patch.dict(os.environ, {"DECK_MAX_WS_CLIENTS": invalid}, clear=False):
                self.assertEqual(
                    deck_server.get_max_ws_clients(),
                    deck_server.DEFAULT_MAX_WS_CLIENTS,
                    f"expected fallback for {invalid!r}",
                )

    def test_bounded_server_ws_defaults_and_validation(self):
        with mock.patch.dict(os.environ, {"DECK_MAX_WS_CLIENTS": "10"}, clear=False):
            srv = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
            try:
                self.assertEqual(srv.max_ws_clients, 10)
            finally:
                srv.server_close()

        for bad in (0, -3, 1.5, True, "4"):
            with self.assertRaises(ValueError):
                deck_server.BoundedThreadingHTTPServer(
                    ("127.0.0.1", 0),
                    deck_server.H,
                    bind_and_activate=False,
                    max_ws_clients=bad,
                )


class TestDeckServerLimits(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_limits_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        for d in (self.sent_dir, self.ring_dir, self.usb_ring, self.assets_dir):
            os.makedirs(d, exist_ok=True)

        self.token = "limits-test-token-0123456789abcdef0123456"

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "DECK_DIR": deck_server.DECK_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "H_timeout": deck_server.H.timeout,
        }

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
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

    def _start_server(self, handler_cls=None, max_workers=4, max_ws_clients=None):
        srv = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            handler_cls or deck_server.H,
            max_workers=max_workers,
            max_ws_clients=max_ws_clients,
        )
        thr = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thr.start()
        self._servers.append((srv, thr))
        return srv, srv.server_address[1]

    def _wait_for_200(self, url, headers=None, timeout=2.0):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            req = urllib.request.Request(url, headers=headers or {})
            try:
                with urllib.request.urlopen(req, timeout=1.0) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    last_err = e
                    time.sleep(0.02)
                    continue
                raise
        raise AssertionError(f"Expected 200 from {url} within {timeout}s, last error: {last_err}")

    def test_slowloris_partial_header_times_out_and_frees_slot(self):
        with mock.patch.dict(os.environ, {"DECK_HTTP_TIMEOUT": "0.25"}, clear=False):
            _, port = self._start_server(max_workers=1)
            t0 = time.monotonic()
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
                # Send incomplete HTTP headers (missing terminating CRLF)
                sock.sendall(b"GET /api/stage2 HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Partial: 1\r\n")
                sock.settimeout(2.0)
                data = sock.recv(1024)
                elapsed = time.monotonic() - t0
                self.assertEqual(data, b"", "server should close stalled slowloris connection")
                self.assertGreaterEqual(elapsed, 0.15)
                self.assertLess(elapsed, 2.0)

            # Verify the single worker slot was released after timeout
            status, _ = self._wait_for_200(
                f"http://127.0.0.1:{port}/api/stage2",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(status, 200)

    def test_send_file_range_handles_write_timeout_and_socket_errors(self):
        asset_path = os.path.join(self.assets_dir, "sample.bin")
        with open(asset_path, "wb") as fh:
            fh.write(b"A" * (128 * 1024))

        for exc in (TimeoutError("timed out"), ConnectionResetError("reset"), OSError("broken")):
            handler = deck_server.H.__new__(deck_server.H)
            handler.headers = {}
            handler.close_connection = False
            handler.send_response = mock.Mock()
            handler.send_header = mock.Mock()
            handler.end_headers = mock.Mock()
            handler.wfile = mock.Mock()
            handler.wfile.write.side_effect = exc

            # Should return cleanly without propagating the socket error
            handler._send_file_range(asset_path)
            self.assertTrue(handler.close_connection)
            self.assertEqual(handler.wfile.write.call_count, 1)

    def test_stalled_assets_write_times_out_and_frees_slot(self):
        # Create an asset large enough to fill loopback socket send+recv buffers
        asset_path = os.path.join(self.assets_dir, "large.bin")
        chunk_1m = b"Z" * (1024 * 1024)
        with open(asset_path, "wb") as fh:
            for _ in range(16):
                fh.write(chunk_1m)

        with mock.patch.dict(os.environ, {"DECK_HTTP_TIMEOUT": "0.25"}, clear=False):
            _, port = self._start_server(max_workers=1)
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                # Shrink receive buffer to encourage kernel backpressure quickly
                try:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                except OSError:
                    pass
                client.settimeout(2.0)
                client.connect(("127.0.0.1", port))
                req = (
                    f"GET /assets/large.bin HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                client.sendall(req)

                # Deliberately do NOT read from client; wait for server write timeout
                # to abort _send_file_range() and release the single worker slot.
                deadline = time.monotonic() + 4.0
                recovered = False
                while time.monotonic() < deadline:
                    check_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/stage2",
                        headers={"Authorization": f"Bearer {self.token}"},
                    )
                    try:
                        with urllib.request.urlopen(check_req, timeout=1.0) as resp:
                            if resp.status == 200:
                                recovered = True
                                break
                    except urllib.error.HTTPError as e:
                        if e.code == 503:
                            time.sleep(0.1)
                            continue
                        raise
                self.assertTrue(
                    recovered,
                    "stalled /assets/ download should time out and release the worker slot",
                )
            finally:
                client.close()

    def test_concurrency_cap_returns_immediate_503_json_and_recovers(self):
        entered = threading.Event()
        release = threading.Event()
        active_lock = threading.Lock()
        active_count = [0]

        class BlockingHandler(deck_server.H):
            def do_GET(self):
                if self.path == "/hold":
                    with active_lock:
                        active_count[0] += 1
                        if active_count[0] >= 2:
                            entered.set()
                    release.wait(timeout=5.0)
                    self._send(200, json.dumps({"ok": True}))
                    return
                self._send(200, json.dumps({"ok": True, "path": self.path}))

        _, port = self._start_server(handler_cls=BlockingHandler, max_workers=2)

        def _hold_request(results, idx):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/hold")
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                results[idx] = resp.status

        results = [None, None]
        t1 = threading.Thread(target=_hold_request, args=(results, 0))
        t2 = threading.Thread(target=_hold_request, args=(results, 1))
        t1.start()
        t2.start()
        self.assertTrue(entered.wait(timeout=3.0), "two workers should enter /hold")

        # 3rd concurrent request must be rejected immediately with 503 JSON
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(f"GET /fast HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii"))
            raw = _read_full_http_response(sock, timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0, "503 rejection should not block")

        head, _, body = raw.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0]
        self.assertIn(b"503 Service Unavailable", status_line)
        self.assertIn(b"Content-Type: application/json", head)
        self.assertIn(b"Connection: close", head)
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("err", payload)

        # Release the 2 held requests and confirm slots recover
        release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertEqual(results, [200, 200])

        status, resp_body = self._wait_for_200(f"http://127.0.0.1:{port}/fast")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(resp_body.decode("utf-8"))["path"], "/fast")

    def test_semaphore_released_after_handler_exception(self):
        calls = [0]

        class FlakyHandler(deck_server.H):
            def do_GET(self):
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError("simulated handler crash")
                self._send(200, json.dumps({"ok": True, "call": calls[0]}))

        srv, port = self._start_server(handler_cls=FlakyHandler, max_workers=1)
        # Silence stderr traceback from handle_error during intentional crash
        srv.handle_error = lambda request, client_address: None

        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(f"GET /boom HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii"))
            _read_full_http_response(sock, timeout=2.0)

        # Semaphore must be released so the next request succeeds with 200
        status, resp_body = self._wait_for_200(f"http://127.0.0.1:{port}/ok")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(resp_body.decode("utf-8"))["call"], 2)

    def test_semaphore_released_when_thread_start_fails(self):
        srv = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            deck_server.H,
            bind_and_activate=False,
            max_workers=1,
        )
        try:
            fake_req = mock.Mock()
            with mock.patch.object(
                deck_server.ThreadingHTTPServer,
                "process_request",
                side_effect=RuntimeError("can't start new thread"),
            ):
                with self.assertRaises(RuntimeError):
                    srv.process_request(fake_req, ("127.0.0.1", 12345))

            # Slot must be available again
            self.assertTrue(srv._sem.acquire(blocking=False))
            srv._sem.release()
        finally:
            srv.server_close()

    def test_overload_write_error_does_not_leak_socket(self):
        srv = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            deck_server.H,
            bind_and_activate=False,
            max_workers=1,
        )
        try:
            # Exhaust the single slot
            self.assertTrue(srv._sem.acquire(blocking=False))
            fake_req = mock.Mock()
            fake_req.sendall.side_effect = BrokenPipeError("peer gone")
            srv.shutdown_request = mock.Mock()

            srv.process_request(fake_req, ("127.0.0.1", 12345))

            fake_req.settimeout.assert_called_once_with(srv._overload_write_timeout)
            srv.shutdown_request.assert_called_once_with(fake_req)
            srv._sem.release()
        finally:
            srv.server_close()

    def test_idle_ws_stays_alive_under_short_handler_timeout(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_HTTP_TIMEOUT", None)
            deck_server.H.timeout = 0.25
            deck_server.S2_CACHE_TTL = 1.0
            deck_server.WS_POLL_INTERVAL = 0.05
            deck_server.WS_HEARTBEAT_INTERVAL = 0.15

            _, port = self._start_server(max_workers=4)
            sock, buf = _ws_connect(port, self.token)
            try:
                # Receive initial snapshot frame
                op, payload = _ws_recv_frame(sock, buf, timeout=2.0)
                self.assertEqual(op, 1)
                first = json.loads(payload.decode("utf-8"))
                self.assertIn("ts", first)

                # Stay idle for > 2.5x H.timeout (0.25s) and verify heartbeats keep arriving
                heartbeats = 0
                deadline = time.monotonic() + 0.75
                while time.monotonic() < deadline:
                    op, payload = _ws_recv_frame(sock, buf, timeout=1.0)
                    self.assertEqual(op, 1)
                    msg = json.loads(payload.decode("utf-8"))
                    if msg.get("hb") is True:
                        heartbeats += 1
                self.assertGreaterEqual(
                    heartbeats,
                    2,
                    "idle /ws client should remain connected past H.timeout and receive heartbeats",
                )
            finally:
                sock.close()

    def test_idle_ws_clients_do_not_starve_http_and_recover_cleanly(self):
        deck_server.S2_CACHE_TTL = 1.0
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 0.2

        srv, port = self._start_server(max_workers=2, max_ws_clients=2)
        ws_clients = []
        try:
            # Open max_workers (2) idle /ws clients and confirm both upgraded and sent initial frame
            for _ in range(2):
                sock, buf = _ws_connect(port, self.token)
                ws_clients.append((sock, buf))
                op, payload = _ws_recv_frame(sock, buf, timeout=2.0)
                self.assertEqual(op, 1)
                self.assertIn("ts", json.loads(payload.decode("utf-8")))

            headers = {"Authorization": f"Bearer {self.token}"}
            # Both HTTP endpoints must succeed even with max_workers idle /ws clients open
            for path in ("/api/stage2", "/api/insights"):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIsInstance(json.loads(resp.read().decode("utf-8")), dict)

            # Excess /ws upgrade must return 503 JSON ws_busy while HTTP remains 200
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as extra:
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                req_raw = (
                    f"GET /ws HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Origin: http://127.0.0.1:{port}\r\n"
                    f"Cookie: deck_token={self.token}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("utf-8")
                extra.sendall(req_raw)
                raw = _read_full_http_response(extra, timeout=2.0)
            head, _, body = raw.partition(b"\r\n\r\n")
            self.assertIn(b"503 Service Unavailable", head.split(b"\r\n", 1)[0])
            self.assertIn(b"Content-Type: application/json", head)
            self.assertIn(b"Connection: close", head)
            err_payload = json.loads(body.decode("utf-8"))
            self.assertFalse(err_payload["ok"])
            self.assertEqual(err_payload["err"], "ws_busy")

            # HTTP still returns 200 after excess /ws rejection
            for path in ("/api/stage2", "/api/insights"):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
        finally:
            for sock, _ in ws_clients:
                try:
                    sock.close()
                except OSError:
                    pass

        # Wait for both /ws handler threads to exit and release their _ws_sem slots cleanly
        deadline = time.monotonic() + 2.0
        recovered_ws = False
        while time.monotonic() < deadline:
            acquired = 0
            while acquired < 2 and srv._ws_sem.acquire(blocking=False):
                acquired += 1
            for _ in range(acquired):
                srv._ws_sem.release()
            if acquired == 2:
                recovered_ws = True
                break
            time.sleep(0.02)
        self.assertTrue(recovered_ws, "all _ws_sem slots should recover after /ws clients close")

        # Verify HTTP semaphore also has full capacity and neither semaphore double-released
        http_acquired = 0
        while http_acquired < 2 and srv._sem.acquire(blocking=False):
            http_acquired += 1
        for _ in range(http_acquired):
            srv._sem.release()
        self.assertEqual(http_acquired, 2)
        with self.assertRaises(ValueError):
            srv._sem.release()
        with self.assertRaises(ValueError):
            srv._ws_sem.release()

        # Verify a new /ws connection succeeds after recovery
        sock, buf = _ws_connect(port, self.token)
        try:
            op, payload = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op, 1)
            self.assertIn("ts", json.loads(payload.decode("utf-8")))
        finally:
            sock.close()

    def test_ws_releases_ws_sem_when_101_flush_fails(self):
        srv = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            deck_server.H,
            bind_and_activate=False,
            max_workers=1,
            max_ws_clients=1,
        )
        try:
            handler = deck_server.H.__new__(deck_server.H)
            handler.server = srv
            handler.headers = {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            }
            handler.close_connection = False
            handler._check_origin_and_host = mock.Mock(return_value=True)
            handler._require_auth = mock.Mock(return_value=True)
            handler.send_response = mock.Mock()
            handler.send_header = mock.Mock()
            handler.end_headers = mock.Mock()
            handler.wfile = mock.Mock()
            handler.wfile.flush.side_effect = BrokenPipeError("client disconnected during 101")

            handler._ws()

            # _ws_sem must be released even though flush raised OSError
            self.assertTrue(srv._ws_sem.acquire(blocking=False))
            srv._ws_sem.release()
        finally:
            srv.server_close()

    def test_ws_configure_keepalive_handles_oserror_and_sets_so_keepalive(self):
        handler = deck_server.H.__new__(deck_server.H)

        failing_sock = mock.Mock()
        failing_sock.setsockopt.side_effect = OSError("unsupported")
        # Must not raise
        handler._configure_ws_keepalive(failing_sock)

        ok_sock = mock.Mock()
        handler._configure_ws_keepalive(ok_sock)
        ok_sock.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    def test_index_html_fetch_est_and_ins_guard_non_ok_and_error_payloads(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn(
            'function fetchINS(){_LAST_FETCH.ins=Date.now();var u="/api/insights";_etagFetch(u,!!(INS&&INS.contacts)).then(function(r){var et=_etagRead(r);if(r.status===304){_etagStore(u,et);return null;}if(!r.ok)throw new Error(r.status);return r.json()',
            html,
        )
        self.assertIn(
            'function fetchEST(){_LAST_FETCH.est=Date.now();fetch("/api/estate").then(function(r){if(!r.ok)throw new Error(r.status);return r.json();}).then(function(d){\n if(!d||d.ok===false||d.err)return;',
            html,
        )


if __name__ == "__main__":
    unittest.main()
