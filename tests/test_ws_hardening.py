#!/usr/bin/env python3
"""Regression tests for WebSocket Close/Ping opcode handling, connection cap, timeout, and handle cleanup."""

import base64
import gc
import json
import os
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import warnings
from http.server import ThreadingHTTPServer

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
    conn.execute(
        "INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:ff', 'TestNet', 6, 2437, -55, 'WPA2', 'Test', 1.0, 2.0)"
    )
    conn.commit()
    conn.close()


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_ws_frame(sock):
    hdr = _recv_exact(sock, 2)
    if hdr is None:
        return None, b""
    opcode = hdr[0] & 0x0F
    length = hdr[1] & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None, b""
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None, b""
        length = struct.unpack("!Q", ext)[0]
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None, b""
    return opcode, payload


def _masked_frame(opcode, payload, mask=b"\x12\x34\x56\x78"):
    assert len(payload) < 126
    hdr = bytes([0x80 | (opcode & 0x0F), 0x80 | len(payload)])
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return hdr + mask + masked


class TestWebSocketHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "OK", "lte_cells": []}, fh)
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"ok": True}, fh)
        with open(os.path.join(self.sent_dir, "decoded_cells.json"), "w", encoding="utf-8") as fh:
            json.dump([], fh)

        self.token = "ws-test-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_sent = deck_server.SENT
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_max_ws = deck_server.MAX_WS_CLIENTS
        self._orig_ws_active = deck_server._WS_ACTIVE

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.MAX_WS_CLIENTS = 8
        with deck_server._WS_LOCK:
            deck_server._WS_ACTIVE = 0

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self._sockets = []

    def tearDown(self):
        for s in self._sockets:
            try:
                s.close()
            except Exception:
                pass
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.SENT = self._orig_sent
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.MAX_WS_CLIENTS = self._orig_max_ws
        with deck_server._WS_LOCK:
            deck_server._WS_ACTIVE = self._orig_ws_active

    def _ws_connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self._sockets.append(sock)
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        req = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("utf-8"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        header_end = buf.find(b"\r\n\r\n")
        head = buf[:header_end] if header_end != -1 else buf
        remainder = buf[header_end + 4 :] if header_end != -1 else b""
        status_line = head.split(b"\r\n", 1)[0]
        return sock, status_line, remainder

    def _ws_open_and_read_first(self):
        sock, status_line, remainder = self._ws_connect()
        self.assertIn(b" 101 ", status_line, f"Expected 101, got {status_line!r}")
        if remainder:
            # Parse first frame from any buffered bytes + socket
            op1, data1 = self._read_frame_with_buf(sock, remainder)
        else:
            op1, data1 = read_ws_frame(sock)
        self.assertEqual(op1, 0x1)
        parsed = json.loads(data1.decode("utf-8"))
        self.assertIn("ts", parsed)
        return sock

    def _read_frame_with_buf(self, sock, initial):
        buf = bytearray(initial)

        def pull(n):
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
            out = bytes(buf[:n])
            del buf[:n]
            return out

        hdr = pull(2)
        if hdr is None:
            return None, b""
        opcode = hdr[0] & 0x0F
        length = hdr[1] & 0x7F
        if length == 126:
            ext = pull(2)
            if ext is None:
                return None, b""
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = pull(8)
            if ext is None:
                return None, b""
            length = struct.unpack("!Q", ext)[0]
        payload = pull(length) if length else b""
        if payload is None:
            return None, b""
        return opcode, payload

    def test_ws_close_frame_terminates_cleanly(self):
        ws = self._ws_open_and_read_first()
        ws.settimeout(4.0)

        # Byte 0: 0x88 (FIN=1, opcode=8 Close), Byte 1: 0x82 (MASK=1, len=2)
        payload = struct.pack("!H", 1000)
        mask = b"\x12\x34\x56\x78"
        close_frame = bytes([0x88, 0x82]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        ws.sendall(close_frame)

        op2, _ = read_ws_frame(ws)
        self.assertTrue(op2 is None or op2 == 0x8, f"Expected Close or EOF, got opcode={op2!r}")
        if op2 == 0x8:
            op3, _ = read_ws_frame(ws)
            self.assertIsNone(op3, f"Expected EOF after server Close frame, got opcode={op3!r}")

    def test_ws_non_close_frame_of_length_8_does_not_close(self):
        ws = self._ws_open_and_read_first()
        ws.settimeout(4.0)

        # Text frame (opcode 0x1) with payload length 8 -> byte 1 is 0x88, so (data[1] & 0x0f) == 8
        ws.sendall(_masked_frame(0x1, b"12345678"))
        op2, data2 = read_ws_frame(ws)
        self.assertEqual(op2, 0x1, f"Expected server to keep pushing text frames, got opcode={op2!r}")
        self.assertIn("ts", json.loads(data2.decode("utf-8")))

        # Cleanly close afterwards
        ws.sendall(_masked_frame(0x8, struct.pack("!H", 1000)))
        op3, _ = read_ws_frame(ws)
        self.assertTrue(op3 is None or op3 == 0x8)

    def test_ws_ping_receives_pong_and_stays_open(self):
        ws = self._ws_open_and_read_first()
        ws.settimeout(4.0)

        ws.sendall(_masked_frame(0x9, b"ping"))
        op2, data2 = read_ws_frame(ws)
        self.assertEqual(op2, 0xA, f"Expected Pong (0xa), got opcode={op2!r}")
        self.assertEqual(data2, b"ping")

        op3, data3 = read_ws_frame(ws)
        self.assertEqual(op3, 0x1)
        self.assertIn("ts", json.loads(data3.decode("utf-8")))

        ws.sendall(_masked_frame(0x8, struct.pack("!H", 1000)))
        op4, _ = read_ws_frame(ws)
        self.assertTrue(op4 is None or op4 == 0x8)

    def test_ws_single_byte_partial_frame_does_not_crash(self):
        ws = self._ws_open_and_read_first()
        ws.settimeout(4.0)

        # Single-byte non-Close frame should not crash or close
        ws.sendall(b"\x81")
        op2, _ = read_ws_frame(ws)
        self.assertEqual(op2, 0x1)

        # Single-byte Close frame should terminate cleanly
        ws.sendall(b"\x88")
        op3, _ = read_ws_frame(ws)
        self.assertTrue(op3 is None or op3 == 0x8)

    def test_ws_concurrent_cap_returns_503_and_releases_slot(self):
        deck_server.MAX_WS_CLIENTS = 2
        ws1 = self._ws_open_and_read_first()
        ws2 = self._ws_open_and_read_first()

        # 3rd concurrent /ws connection must be rejected with 503
        ws3, status3, _ = self._ws_connect()
        self.assertIn(b" 503 ", status3, f"Expected 503 when cap exceeded, got {status3!r}")
        ws3.close()

        # Close ws1 cleanly and verify slot is released
        ws1.settimeout(4.0)
        ws1.sendall(_masked_frame(0x8, struct.pack("!H", 1000)))
        op, _ = read_ws_frame(ws1)
        self.assertTrue(op is None or op == 0x8)
        ws1.close()

        # Wait briefly for handler thread's finally block to release slot
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with deck_server._WS_LOCK:
                if deck_server._WS_ACTIVE < 2:
                    break
            time.sleep(0.05)

        ws4 = self._ws_open_and_read_first()
        for ws in (ws2, ws4):
            ws.settimeout(4.0)
            ws.sendall(_masked_frame(0x8, struct.pack("!H", 1000)))
            read_ws_frame(ws)
            ws.close()

        deadline = time.time() + 2.0
        while time.time() < deadline:
            with deck_server._WS_LOCK:
                if deck_server._WS_ACTIVE == 0:
                    break
            time.sleep(0.05)
        with deck_server._WS_LOCK:
            self.assertEqual(deck_server._WS_ACTIVE, 0)

    def test_wifi_rows_and_s2_bundle_close_sqlite_and_files(self):
        opened = []
        orig_s2_db = deck_server.s2_db

        class TrackingConn:
            def __init__(self, conn):
                self._conn = conn
                self.closed = False

            def execute(self, *args, **kwargs):
                return self._conn.execute(*args, **kwargs)

            def close(self):
                self.closed = True
                return self._conn.close()

        def tracked_s2_db():
            tc = TrackingConn(orig_s2_db())
            opened.append(tc)
            return tc

        deck_server.s2_db = tracked_s2_db
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                rows = deck_server.wifi_rows()
                bundle = deck_server.s2_bundle()
                gc.collect()

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["ssid"], "TestNet")
            self.assertEqual(bundle["state"], {"lte": "OK", "lte_cells": []})
            self.assertEqual(bundle["watchdog"], {"ok": True})
            self.assertGreaterEqual(len(opened), 4)
            self.assertTrue(all(tc.closed for tc in opened), "All SQLite connections must be closed")
            res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(res_warnings, [], f"Unexpected ResourceWarnings: {[str(w.message) for w in res_warnings]}")

            # Also verify connections close when SQLite raises an error
            opened.clear()
            bad_db = os.path.join(self.tmpdir, "empty.db")
            sqlite3.connect(bad_db).close()
            deck_server.RFDB = bad_db
            self.assertEqual(deck_server.wifi_rows(), [])
            deck_server.s2_bundle()
            self.assertGreaterEqual(len(opened), 4)
            self.assertTrue(all(tc.closed for tc in opened), "SQLite connections must close on query error")
        finally:
            deck_server.s2_db = orig_s2_db


if __name__ == "__main__":
    unittest.main()
