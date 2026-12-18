#!/usr/bin/env python3
"""Unit and loopback integration tests for Ghost Deck WebSocket RFC 6455 frame handling."""

import base64
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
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


def _build_client_frame(opcode, payload=b"", masked=True, fin=True, mask_key=b"\x12\x34\x56\x78"):
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0f)
    n = len(payload)
    mask_bit = 0x80 if masked else 0x00
    if n < 126:
        hdr = bytes([b0, mask_bit | n])
    elif n < 65536:
        hdr = bytes([b0, mask_bit | 126]) + n.to_bytes(2, "big")
    else:
        hdr = bytes([b0, mask_bit | 127]) + n.to_bytes(8, "big")
    if masked:
        masked_payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return hdr + mask_key + masked_payload
    return hdr + payload


def _recv_exact(sock, count):
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("socket closed before expected bytes arrived")
        buf.extend(chunk)
    return bytes(buf)


def _read_server_frame(sock):
    hdr = _recv_exact(sock, 2)
    fin = bool(hdr[0] & 0x80)
    opcode = hdr[0] & 0x0f
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7f
    if length == 126:
        length = int.from_bytes(_recv_exact(sock, 2), "big")
    elif length == 127:
        length = int.from_bytes(_recv_exact(sock, 8), "big")
    mask_key = _recv_exact(sock, 4) if masked else None
    payload = _recv_exact(sock, length) if length else b""
    if mask_key:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return fin, opcode, masked, payload


class TestWSFrameParserUnit(unittest.TestCase):
    def test_parse_masked_close_frame(self):
        frame = _build_client_frame(8, b"\x03\xe8", masked=True)
        parsed = deck_server.H._parse_ws_frame(frame)
        self.assertEqual(parsed, (8, b"\x03\xe8", len(frame)))

    def test_parse_8_byte_masked_text_frame(self):
        # Byte 1 is 0x88 (MASK | 8), which previously triggered false Close detection
        frame = _build_client_frame(1, b"12345678", masked=True)
        self.assertEqual(frame[1], 0x88)
        parsed = deck_server.H._parse_ws_frame(frame)
        self.assertEqual(parsed, (1, b"", len(frame)))

    def test_parse_masked_ping_payload_up_to_125_bytes(self):
        payload = bytes(range(125))
        frame = _build_client_frame(9, payload, masked=True, mask_key=b"\xaa\xbb\xcc\xdd")
        parsed = deck_server.H._parse_ws_frame(frame)
        self.assertEqual(parsed, (9, payload, len(frame)))

    def test_reject_oversized_or_fragmented_control_frame(self):
        oversized_ping = _build_client_frame(9, b"x" * 126, masked=True)
        self.assertIsNone(deck_server.H._parse_ws_frame(oversized_ping))
        fragmented_ping = _build_client_frame(9, b"hi", masked=True, fin=False)
        self.assertIsNone(deck_server.H._parse_ws_frame(fragmented_ping))

    def test_reject_truncated_frames_without_index_error(self):
        self.assertIsNone(deck_server.H._parse_ws_frame(b""))
        self.assertIsNone(deck_server.H._parse_ws_frame(b"\x89"))
        self.assertIsNone(deck_server.H._parse_ws_frame(b"\x89\x84\x01\x02"))
        self.assertIsNone(deck_server.H._parse_ws_frame(b"\x89\x84\x01\x02\x03\x04\xaa\xbb"))
        self.assertIsNone(deck_server.H._parse_ws_frame(b"\x81\xfe\x00"))


class TestDeckServerWebSocket(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-ws-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE
        self._orig_s2_bundle = deck_server.s2_bundle

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.s2_bundle = lambda: {"ok": True, "ts": 1}

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        deck_server.s2_bundle = self._orig_s2_bundle

    def _connect_ws(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(5)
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
        # Read HTTP 101 response headers cleanly without over-reading into the first WS frame
        hdr_buf = bytearray()
        while b"\r\n\r\n" not in hdr_buf:
            ch = sock.recv(1)
            if not ch:
                sock.close()
                raise EOFError("closed during handshake")
            hdr_buf.extend(ch)
        self.assertTrue(hdr_buf.startswith(b"HTTP/1.0 101") or hdr_buf.startswith(b"HTTP/1.1 101"), bytes(hdr_buf))
        # Drain initial s2_bundle() Text push frame
        fin, opcode, masked, payload = _read_server_frame(sock)
        self.assertTrue(fin)
        self.assertEqual(opcode, 1)
        self.assertFalse(masked)
        self.assertEqual(json.loads(payload.decode("utf-8")), {"ok": True, "ts": 1})
        return sock

    def test_masked_close_frame_closes_cleanly(self):
        with self._connect_ws() as sock:
            sock.sendall(_build_client_frame(8, b"\x03\xe8", masked=True))
            fin, opcode, masked, payload = _read_server_frame(sock)
            self.assertTrue(fin)
            self.assertEqual(opcode, 8)
            self.assertFalse(masked)
            self.assertEqual(payload, b"")
            # Server should close the connection immediately after sending Close
            sock.settimeout(1.0)
            self.assertEqual(sock.recv(64), b"")

    def test_eight_byte_masked_text_frame_keeps_connection_alive(self):
        with self._connect_ws() as sock:
            text_frame = _build_client_frame(1, b"12345678", masked=True)
            self.assertEqual(text_frame[1], 0x88)
            sock.sendall(text_frame)
            # Follow up with a masked Ping to confirm the server did not disconnect
            sock.sendall(_build_client_frame(9, b"alive", masked=True))
            fin, opcode, masked, payload = _read_server_frame(sock)
            self.assertTrue(fin)
            self.assertEqual(opcode, 10)
            self.assertFalse(masked)
            self.assertEqual(payload, b"alive")
            # Clean close
            sock.sendall(_build_client_frame(8, b"", masked=True))
            _read_server_frame(sock)

    def test_masked_ping_receives_unmasked_pong_echo(self):
        with self._connect_ws() as sock:
            for ping_payload in (b"", b"ghost-deck-ping", bytes(range(64))):
                sock.sendall(_build_client_frame(9, ping_payload, masked=True, mask_key=b"\xde\xad\xbe\xef"))
                fin, opcode, masked, payload = _read_server_frame(sock)
                self.assertTrue(fin)
                self.assertEqual(opcode, 10)
                self.assertFalse(masked)
                self.assertEqual(payload, ping_payload)
            # Masked Pong from client should also be ignored without disconnecting
            sock.sendall(_build_client_frame(10, b"pong-ignored", masked=True))
            sock.sendall(_build_client_frame(9, b"still-here", masked=True))
            fin, opcode, masked, payload = _read_server_frame(sock)
            self.assertEqual((fin, opcode, masked, payload), (True, 10, False, b"still-here"))
            sock.sendall(_build_client_frame(8, b"", masked=True))
            _read_server_frame(sock)

    def test_truncated_and_invalid_control_frames_do_not_crash_handler(self):
        cases = [
            ("one_byte_frame", b"\x89"),
            ("incomplete_masked_ping", b"\x89\x85\x01\x02\x03\x04\xaa\xbb"),
            ("oversized_control_frame", _build_client_frame(9, b"z" * 126, masked=True)),
        ]
        for label, bad_bytes in cases:
            with self.subTest(case=label):
                with self._connect_ws() as sock:
                    sock.sendall(bad_bytes)
                    # Wait for the next scheduled 2s s2_bundle() Text push to prove the handler stayed alive
                    fin, opcode, masked, payload = _read_server_frame(sock)
                    self.assertTrue(fin)
                    self.assertEqual(opcode, 1)
                    self.assertFalse(masked)
                    self.assertEqual(json.loads(payload.decode("utf-8")), {"ok": True, "ts": 1})
                    # Confirm the handler still processes a valid Ping and Close afterward
                    sock.sendall(_build_client_frame(9, b"ok-after-bad", masked=True))
                    fin, opcode, masked, payload = _read_server_frame(sock)
                    self.assertEqual((fin, opcode, masked, payload), (True, 10, False, b"ok-after-bad"))
                    sock.sendall(_build_client_frame(8, b"", masked=True))
                    fin, opcode, masked, payload = _read_server_frame(sock)
                    self.assertEqual((fin, opcode, masked, payload), (True, 8, False, b""))


if __name__ == "__main__":
    unittest.main()
