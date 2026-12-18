#!/usr/bin/env python3
"""Unit and integration tests for s2_bundle SQLite hygiene, snapshot caching, and WebSocket heartbeats."""

import base64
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
import urllib.request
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
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "TestAP", 6, 2437, -58, "WPA2", "TestVendor", now - 600, now - 5),
    )
    conn.execute("INSERT INTO cells VALUES (?,?,?)", (now, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])))
    conn.execute(
        "INSERT INTO sib1 VALUES (?,?,?)",
        (now, 101, json.dumps({"cell_id": 98765, "tac": 42, "mcc": 310, "mnc": 260})),
    )
    conn.commit()
    conn.close()


def _ws_connect(port, token):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET /ws?token={token} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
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


class TestSnapshotCacheAndWS(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_cache_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.state_file = os.path.join(self.sent_dir, "deck_state.json")
        self.wd_file = os.path.join(self.sent_dir, "watchdog_state.json")
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "LIVE",
                    "wifi_networks": 1,
                    "lte_diag_bytes": 102400,
                    "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -80}],
                },
                fh,
            )
        with open(self.wd_file, "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)

        self.token = "cache-test-token-0123456789abcdef01234567"

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "s2_db": deck_server.s2_db,
            "s2_bundle": deck_server.s2_bundle,
        }

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()

    def test_s2_bundle_opens_and_closes_one_sqlite_conn_and_leaks_zero_fds(self):
        opens = 0
        closes = 0
        orig_s2_db = deck_server.s2_db

        class TrackedCtx:
            def __init__(self, cm):
                self._cm = cm
                self._closed = False

            def __enter__(self):
                return self._cm.__enter__()

            def __exit__(self, exc_type, exc, tb):
                nonlocal closes
                try:
                    return self._cm.__exit__(exc_type, exc, tb)
                finally:
                    if not self._closed:
                        self._closed = True
                        closes += 1

        def tracked_s2_db():
            nonlocal opens
            opens += 1
            return TrackedCtx(orig_s2_db())

        deck_server.s2_db = tracked_s2_db

        # Warm up once, then measure FDs across 50 repeated calls
        first = deck_server.s2_bundle()
        self.assertEqual(opens, 1)
        self.assertEqual(closes, 1)
        self.assertEqual(len(first["wifi"]), 1)
        self.assertEqual(first["cells_n"], 1)
        self.assertEqual(first["gnss_n"], 0)
        self.assertEqual(first["state"]["lte_cells"][0]["cell_id"], 98765)

        fd_dir = "/proc/self/fd"
        fds_before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None
        for _ in range(50):
            deck_server.s2_bundle()
        fds_after = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None

        self.assertEqual(opens, 51)
        self.assertEqual(closes, 51)
        if fds_before is not None and fds_after is not None:
            self.assertEqual(fds_after, fds_before, "s2_bundle leaked open file descriptors")

    def test_concurrent_ws_clients_share_single_s2_bundle_per_cache_window(self):
        deck_server.S2_CACHE_TTL = 2.0
        deck_server.WS_POLL_INTERVAL = 0.25
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        build_count = 0
        build_lock = threading.Lock()
        orig_s2_bundle = deck_server.s2_bundle

        def counted_s2_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
            time.sleep(0.05)  # widen concurrency window so all 3 clients contend
            return orig_s2_bundle()

        deck_server.s2_bundle = counted_s2_bundle

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        clients = []
        try:
            # Connect 3 WebSocket clients simultaneously
            results = [None, None, None]
            errors = []

            def connect_and_read(idx):
                try:
                    sock, buf = _ws_connect(port, self.token)
                    clients.append(sock)
                    _, payload = _ws_recv_frame(sock, buf, timeout=3.0)
                    results[idx] = payload
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=connect_and_read, args=(i,)) for i in range(3)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)

            self.assertEqual(errors, [])
            for payload in results:
                self.assertIsNotNone(payload)
            # All 3 clients must receive the exact same cached serialized payload
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[1], results[2])

            # /api/stage2 within the same TTL window should also hit the cache
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stage2",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                http_payload = resp.read()
            self.assertEqual(http_payload, results[0])

            # s2_bundle must have been called exactly once across 3 WS clients + 1 HTTP client
            self.assertEqual(build_count, 1)
        finally:
            for sock in clients:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()

    def test_ws_skips_unchanged_frames_emits_heartbeats_and_pushes_on_change(self):
        deck_server.S2_CACHE_TTL = 0.05
        deck_server.WS_POLL_INTERVAL = 0.1
        deck_server.WS_HEARTBEAT_INTERVAL = 0.35

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        sock = None
        try:
            sock, buf = _ws_connect(port, self.token)

            # Frame 1: initial full bundle
            _, raw1 = _ws_recv_frame(sock, buf, timeout=2.0)
            msg1 = json.loads(raw1.decode("utf-8"))
            self.assertNotIn("hb", msg1)
            self.assertEqual(msg1["state"]["lte_diag_bytes"], 102400)

            # Frame 2: state unchanged across multiple poll ticks -> must be a lightweight heartbeat, NOT full bundle
            _, raw2 = _ws_recv_frame(sock, buf, timeout=2.0)
            msg2 = json.loads(raw2.decode("utf-8"))
            self.assertTrue(msg2.get("hb"))
            self.assertIn("ts", msg2)
            self.assertLess(len(raw2), 64)

            # Mutate state -> next frame should be a new full bundle with updated data
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "lte": "DIAG_LIVE_VIA_USB",
                        "wifi": "LIVE",
                        "wifi_networks": 2,
                        "lte_diag_bytes": 204800,
                        "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -76}],
                    },
                    fh,
                )

            got_update = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                _, raw_next = _ws_recv_frame(sock, buf, timeout=1.0)
                msg_next = json.loads(raw_next.decode("utf-8"))
                if not msg_next.get("hb"):
                    self.assertEqual(msg_next["state"]["lte_diag_bytes"], 204800)
                    self.assertEqual(msg_next["state"]["wifi_networks"], 2)
                    got_update = True
                    break
            self.assertTrue(got_update, "Expected full bundle frame after state change")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
