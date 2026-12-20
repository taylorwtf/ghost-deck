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


def _ws_connect(port, token, extra_headers=None):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    extra = "".join(f"{k}: {v}\r\n" for k, v in (extra_headers or {}).items())
    req = (
        f"GET /ws HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"Cookie: deck_token={token}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"{extra}\r\n"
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
        sock.close()
        raise RuntimeError(f"WS upgrade failed: {head!r}")
    return sock, bytearray(rest)


def _ws_raw_handshake(port, raw_req):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw_req.encode("utf-8"))
        sock.settimeout(2.0)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        return buf


def _ws_encode_client_frame(opcode, payload=b"", masked=True, mask_key=b"\x12\x34\x56\x78", fin=True):
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    mask_bit = 0x80 if masked else 0x00
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, mask_bit | n])
    elif n < 65536:
        hdr = bytes([b0, mask_bit | 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([b0, mask_bit | 127]) + struct.pack("!Q", n)
    if masked:
        masked_payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return hdr + mask_key + masked_payload
    return hdr + payload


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
            "WS_MAX_CONNECTIONS": deck_server.WS_MAX_CONNECTIONS,
            "WS_WRITE_TIMEOUT": deck_server.WS_WRITE_TIMEOUT,
            "WS_MAX_FRAME_PAYLOAD": deck_server.WS_MAX_FRAME_PAYLOAD,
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

        class TrackedConn:
            def __init__(self, inner):
                self._inner = inner
                self._closed = False

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def close(self):
                nonlocal closes
                if not self._closed:
                    self._closed = True
                    closes += 1
                return self._inner.close()

        def tracked_s2_db():
            nonlocal opens
            opens += 1
            return TrackedConn(orig_s2_db())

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

    def test_idle_get_s2_snapshot_skips_rebuilds_when_inputs_unchanged(self):
        deck_server.S2_CACHE_TTL = 0.02
        build_count = 0
        build_lock = threading.Lock()
        orig_s2_bundle = deck_server.s2_bundle

        def counted_s2_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
            return orig_s2_bundle()

        deck_server.s2_bundle = counted_s2_bundle

        # Initial cold build
        p1, h1 = deck_server.get_s2_snapshot()
        self.assertEqual(build_count, 1)

        # Repeated calls well past multiple TTL windows with zero file mutations
        for _ in range(8):
            time.sleep(0.03)
            p_next, h_next = deck_server.get_s2_snapshot()
            self.assertEqual((p_next, h_next), (p1, h1))

        # Allow any mistakenly spawned background thread to run before asserting
        time.sleep(0.05)
        self.assertEqual(
            build_count,
            1,
            "Unchanged stage-2 inputs must not trigger s2_bundle() rebuilds",
        )

        # invalidate_s2_cache() must still force an immediate rebuild
        deck_server.invalidate_s2_cache()
        deck_server.get_s2_snapshot()
        self.assertEqual(build_count, 2)

    def test_each_stage2_input_mutation_triggers_rebuild_and_ws_push(self):
        # Use WAL mode on rf.db so we can verify rf.db-wal writes trigger rebuilds
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
        conn.close()

        deck_server.S2_CACHE_TTL = 0.02
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        sock = None
        writer = None
        try:
            sock, buf = _ws_connect(port, self.token)
            _, raw0 = _ws_recv_frame(sock, buf, timeout=2.0)
            msg0 = json.loads(raw0.decode("utf-8"))
            self.assertNotIn("hb", msg0)

            def wait_for_ws_msg(predicate, label):
                deadline = time.monotonic() + 2.0
                last = None
                while time.monotonic() < deadline:
                    _, raw = _ws_recv_frame(sock, buf, timeout=1.0)
                    msg = json.loads(raw.decode("utf-8"))
                    if msg.get("hb"):
                        continue
                    last = msg
                    if predicate(msg):
                        return msg
                self.fail(f"Timed out waiting for WS update after {label}; last={last}")

            # 1. deck_state.json
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "lte": "STANDBY",
                        "wifi": "LIVE",
                        "wifi_networks": 5,
                        "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -75}],
                    },
                    fh,
                )
            wait_for_ws_msg(
                lambda m: (m.get("state") or {}).get("wifi_networks") == 5,
                "deck_state.json",
            )

            # 2. watchdog_state.json
            with open(self.wd_file, "w", encoding="utf-8") as fh:
                json.dump({"rules_active": ["NEW_BSSID", "PAGING_SPIKE"], "alerts": [{"id": 1}]}, fh)
            wait_for_ws_msg(
                lambda m: len((m.get("watchdog") or {}).get("alerts") or []) == 1,
                "watchdog_state.json",
            )

            # 3. decoded_cells.json
            with open(os.path.join(self.sent_dir, "decoded_cells.json"), "w", encoding="utf-8") as fh:
                json.dump([{"pci": 202, "earfcn": 2100, "tac": 99}], fh)
            wait_for_ws_msg(
                lambda m: any(c.get("pci") == 202 for c in (m.get("state") or {}).get("lte_cells") or []),
                "decoded_cells.json",
            )

            # 4. phy_rssi.json
            with open(os.path.join(self.sent_dir, "phy_rssi.json"), "w", encoding="utf-8") as fh:
                json.dump({"last_rssi": -61}, fh)
            wait_for_ws_msg(
                lambda m: (m.get("phy") or {}).get("last_rssi") == -61,
                "phy_rssi.json",
            )

            # 5. mib_obs.json
            with open(os.path.join(self.sent_dir, "mib_obs.json"), "w", encoding="utf-8") as fh:
                json.dump({"obs": 7}, fh)
            wait_for_ws_msg(
                lambda m: (m.get("mib") or {}).get("obs") == 7,
                "mib_obs.json",
            )

            # 6. paging_obs.json
            with open(os.path.join(self.sent_dir, "paging_obs.json"), "w", encoding="utf-8") as fh:
                json.dump({"pages": 13}, fh)
            wait_for_ws_msg(
                lambda m: (m.get("paging") or {}).get("pages") == 13,
                "paging_obs.json",
            )

            # 7. ha_ok
            ha_path = os.path.join(self.sent_dir, "ha_ok")
            with open(ha_path, "w", encoding="utf-8") as fh:
                fh.write("ok\n")
            wait_for_ws_msg(lambda m: m.get("ha_ts") is not None, "ha_ok")

            # 8. rf.db via WAL write (rf.db-wal grows without checkpointing main db)
            writer = sqlite3.connect(self.db_path)
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "INSERT INTO cells VALUES (?,?,?)",
                (time.time(), "ABSENT", json.dumps([{"pci": 303, "earfcn": 2100}])),
            )
            writer.commit()
            self.assertGreater(os.path.getsize(self.db_path + "-wal"), 0)
            wait_for_ws_msg(lambda m: m.get("cells_n") == 2, "rf.db-wal")

            # 9. RING_DIR file
            with open(os.path.join(self.ring_dir, "seg_0001.pcap"), "wb") as fh:
                fh.write(b"\x00" * 512)
            wait_for_ws_msg(
                lambda m: any(r.get("name") == "seg_0001.pcap" for r in (m.get("ring") or [])),
                "RING_DIR",
            )

            # 10. USB_RING file
            with open(os.path.join(self.usb_ring, "diag_0001.dlf"), "wb") as fh:
                fh.write(b"\x00" * 1024)
            wait_for_ws_msg(
                lambda m: any(r.get("name") == "usb__diag_0001.dlf" for r in (m.get("ring") or []))
                and (m.get("state") or {}).get("lte") == "DIAG_LIVE_VIA_USB"
                and (m.get("state") or {}).get("lte_diag_bytes") == 1024,
                "USB_RING",
            )
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()

    def test_usb_ring_freshness_expiry_invalidates_diag_live_without_disk_writes(self):
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "LIVE", "lte_cells": []}, fh)

        usb_file = os.path.join(self.usb_ring, "expiring.dlf")
        with open(usb_file, "wb") as fh:
            fh.write(b"x" * 2048)
        # Set mtime to 0.20s before the 900-second freshness window expires
        almost_stale = time.time() - (deck_server.USB_FRESH_WINDOW - 0.20)
        os.utime(usb_file, (almost_stale, almost_stale))

        deck_server.S2_CACHE_TTL = 0.02
        build_count = 0
        orig_s2_bundle = deck_server.s2_bundle

        def counted_s2_bundle():
            nonlocal build_count
            build_count += 1
            return orig_s2_bundle()

        deck_server.s2_bundle = counted_s2_bundle
        deck_server.invalidate_s2_cache()

        # Initial build sees fresh USB artifact -> DIAG_LIVE_VIA_USB
        p1, _ = deck_server.get_s2_snapshot()
        b1 = json.loads(p1.decode("utf-8"))
        self.assertEqual(b1["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(b1["state"]["lte_diag_bytes"], 2048)
        self.assertEqual(build_count, 1)

        # Wait past the 900s freshness threshold with ZERO disk writes
        time.sleep(0.30)

        # Trigger background rebuild on expiry, then wait for swap
        deadline = time.monotonic() + 1.5
        b2 = b1
        while time.monotonic() < deadline:
            p2, _ = deck_server.get_s2_snapshot()
            b2 = json.loads(p2.decode("utf-8"))
            if b2["state"]["lte"] == "STANDBY":
                break
            time.sleep(0.02)

        self.assertEqual(b2["state"]["lte"], "STANDBY")
        self.assertNotIn("lte_diag_bytes", b2["state"])
        self.assertEqual(build_count, 2)

        # Further idle polls past TTL must not trigger additional rebuilds
        for _ in range(5):
            time.sleep(0.03)
            deck_server.get_s2_snapshot()
        time.sleep(0.05)
        self.assertEqual(build_count, 2)

    def test_s2_bundle_scans_usb_ring_once_with_identical_ring_and_lte_fields(self):
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "LIVE", "lte_cells": []}, fh)
        with open(os.path.join(self.ring_dir, "a.pcap"), "wb") as fh:
            fh.write(b"1" * 100)
        with open(os.path.join(self.usb_ring, "b.dlf"), "wb") as fh:
            fh.write(b"2" * 300)
        with open(os.path.join(self.usb_ring, "c.pcap"), "wb") as fh:
            fh.write(b"3" * 400)
        with open(os.path.join(self.usb_ring, ".hidden.dlf"), "wb") as fh:
            fh.write(b"4" * 999)

        orig_scandir = os.scandir
        usb_scans = 0

        def counted_scandir(path="."):
            nonlocal usb_scans
            if path == self.usb_ring:
                usb_scans += 1
            return orig_scandir(path)

        deck_server.os.scandir = counted_scandir
        try:
            bundle = deck_server.s2_bundle()
        finally:
            deck_server.os.scandir = orig_scandir

        self.assertEqual(usb_scans, 1, "s2_bundle() must scan USB_RING only once per rebuild")
        self.assertEqual(bundle["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(bundle["state"]["lte_diag_bytes"], 700)
        self.assertEqual(bundle["ring"], deck_server.ring_files())
        self.assertEqual(
            bundle["ring"],
            [
                {"name": "a.pcap", "size": 100},
                {"name": "usb__b.dlf", "size": 300},
                {"name": "usb__c.pcap", "size": 400},
            ],
        )

    def _wait_for_active_conns(self, expected, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if deck_server._WS_ACTIVE_CONNS == expected:
                return
            time.sleep(0.02)
        self.assertEqual(deck_server._WS_ACTIVE_CONNS, expected)

    def test_ws_max_connections_returns_503_and_releases_slots(self):
        deck_server.WS_MAX_CONNECTIONS = 2
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        socks = []
        try:
            s1, b1 = _ws_connect(port, self.token)
            socks.append(s1)
            _ws_recv_frame(s1, b1, timeout=2.0)

            s2, b2 = _ws_connect(port, self.token)
            socks.append(s2)
            _ws_recv_frame(s2, b2, timeout=2.0)

            self.assertEqual(deck_server._WS_ACTIVE_CONNS, 2)

            # 3rd connection must be rejected with 503
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            resp = _ws_raw_handshake(
                port,
                f"GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Origin: http://127.0.0.1:{port}\r\n"
                f"Cookie: deck_token={self.token}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n",
            )
            status_line = resp.split(b"\r\n", 1)[0]
            self.assertIn(b"503", status_line, resp[:120])

            # Closing one client releases its slot so another client can connect
            s1.close()
            socks.remove(s1)
            self._wait_for_active_conns(1)

            s3, b3 = _ws_connect(port, self.token)
            socks.append(s3)
            _ws_recv_frame(s3, b3, timeout=2.0)
            self.assertEqual(deck_server._WS_ACTIVE_CONNS, 2)
        finally:
            for s in socks:
                try:
                    s.close()
                except Exception:
                    pass
            self._wait_for_active_conns(0)
            httpd.shutdown()
            httpd.server_close()

    def test_ws_handshake_validation_returns_400_and_426(self):
        deck_server.WS_POLL_INTERVAL = 0.05
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        valid_key = base64.b64encode(os.urandom(16)).decode("ascii")

        def make_req(upgrade="websocket", conn="Upgrade", ver="13", key=valid_key):
            lines = [
                "GET /ws HTTP/1.1",
                f"Host: 127.0.0.1:{port}",
                f"Origin: http://127.0.0.1:{port}",
                f"Cookie: deck_token={self.token}",
            ]
            if upgrade is not None:
                lines.append(f"Upgrade: {upgrade}")
            if conn is not None:
                lines.append(f"Connection: {conn}")
            if ver is not None:
                lines.append(f"Sec-WebSocket-Version: {ver}")
            if key is not None:
                lines.append(f"Sec-WebSocket-Key: {key}")
            return "\r\n".join(lines) + "\r\n\r\n"

        try:
            # 400 cases: missing/invalid Upgrade, Connection, Version, Key
            bad_400_cases = [
                ("missing Upgrade", make_req(upgrade=None)),
                ("bad Upgrade", make_req(upgrade="h2c")),
                ("missing Connection", make_req(conn=None)),
                ("bad Connection", make_req(conn="keep-alive")),
                ("missing Version", make_req(ver=None)),
                ("missing Key", make_req(key=None)),
                ("short Key", make_req(key="AAAA")),
                ("non-base64 Key", make_req(key="not-valid-base64!!!!")),
                ("wrong-length base64 Key", make_req(key=base64.b64encode(b"short").decode("ascii"))),
            ]
            for label, raw_req in bad_400_cases:
                resp = _ws_raw_handshake(port, raw_req)
                status_line = resp.split(b"\r\n", 1)[0]
                self.assertIn(b"400", status_line, f"{label}: got {resp[:120]!r}")

            # 426 case: unsupported Sec-WebSocket-Version must include Sec-WebSocket-Version: 13
            resp_426 = _ws_raw_handshake(port, make_req(ver="8"))
            head_426 = resp_426.split(b"\r\n\r\n", 1)[0]
            self.assertIn(b"426", head_426.split(b"\r\n", 1)[0], head_426)
            self.assertIn(b"Sec-WebSocket-Version: 13", head_426, head_426)

            # Multi-token Connection header (e.g. Firefox "keep-alive, Upgrade") must succeed
            resp_101 = _ws_raw_handshake(port, make_req(conn="keep-alive, Upgrade"))
            self.assertIn(b"101", resp_101.split(b"\r\n", 1)[0], resp_101[:120])
            self._wait_for_active_conns(0)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_ws_masked_frames_len_8_and_24_stay_open_and_ping_pong_close(self):
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        sock = None
        try:
            sock, buf = _ws_connect(port, self.token)
            op0, raw0 = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op0, 0x1)
            self.assertNotIn("hb", json.loads(raw0.decode("utf-8")))

            # Masked client frames of length 8 and 24 (both have payload_len & 0x0f == 8)
            sock.sendall(_ws_encode_client_frame(0x1, b"12345678", masked=True))
            sock.sendall(_ws_encode_client_frame(0x1, b"x" * 24, masked=True))

            # Send a masked PING split across two TCP chunks and verify unmasked PONG echo
            ping_payload = b"ghost-ping-42"
            ping_frame = _ws_encode_client_frame(0x9, ping_payload, masked=True)
            sock.sendall(ping_frame[:3])
            time.sleep(0.03)
            sock.sendall(ping_frame[3:])

            op_pong, pong_payload = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op_pong, 0xA)
            self.assertEqual(pong_payload, ping_payload)

            # Send a masked CLOSE frame and verify server replies with CLOSE and disconnects
            close_payload = struct.pack("!H", 1000)
            sock.sendall(_ws_encode_client_frame(0x8, close_payload, masked=True))
            op_close, resp_close = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op_close, 0x8)
            self.assertEqual(resp_close, close_payload)

            # Next read should hit EOF cleanly
            with self.assertRaises(EOFError):
                _ws_recv_frame(sock, buf, timeout=2.0)
            self._wait_for_active_conns(0)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()

    def test_ws_rejects_unmasked_and_oversized_client_frames(self):
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0
        deck_server.WS_MAX_FRAME_PAYLOAD = 64

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        try:
            # 1. Unmasked client frame -> CLOSE with 1002
            s1, b1 = _ws_connect(port, self.token)
            try:
                _ws_recv_frame(s1, b1, timeout=2.0)
                s1.sendall(_ws_encode_client_frame(0x1, b"hello", masked=False))
                op, payload = _ws_recv_frame(s1, b1, timeout=2.0)
                self.assertEqual(op, 0x8)
                self.assertEqual(struct.unpack("!H", payload)[0], 1002)
            finally:
                s1.close()
            self._wait_for_active_conns(0)

            # 2. Oversized client frame -> CLOSE with 1009
            s2, b2 = _ws_connect(port, self.token)
            try:
                _ws_recv_frame(s2, b2, timeout=2.0)
                s2.sendall(_ws_encode_client_frame(0x1, b"A" * 65, masked=True))
                op, payload = _ws_recv_frame(s2, b2, timeout=2.0)
                self.assertEqual(op, 0x8)
                self.assertEqual(struct.unpack("!H", payload)[0], 1009)
            finally:
                s2.close()
            self._wait_for_active_conns(0)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_ws_stalled_client_write_and_partial_frame_timeouts_release_slot(self):
        deck_server.WS_WRITE_TIMEOUT = 0.2
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 0.05
        deck_server.S2_CACHE_TTL = 0.01

        # Test 1: stalled write via blocked sendall raises timeout and releases slot
        stalled_hit = threading.Event()

        class StalledWriteHandler(deck_server.H):
            def _ws(self):
                orig_conn = self.connection

                class SlowSendSocket:
                    def __init__(self, inner):
                        self._inner = inner
                        self._writes = 0

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def fileno(self):
                        return self._inner.fileno()

                    def settimeout(self, t):
                        self._timeout = t
                        return self._inner.settimeout(t)

                    def sendall(self, data):
                        self._writes += 1
                        if self._writes >= 2:
                            stalled_hit.set()
                            time.sleep(self._timeout)
                            raise socket.timeout("timed out")
                        return self._inner.sendall(data)

                self.connection = SlowSendSocket(orig_conn)
                try:
                    return super()._ws()
                finally:
                    self.connection = orig_conn

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), StalledWriteHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        s1 = None
        s2 = None
        try:
            s1, b1 = _ws_connect(port, self.token)
            _ws_recv_frame(s1, b1, timeout=2.0)
            self.assertTrue(stalled_hit.wait(timeout=2.0), "Expected second WS write to trigger timeout")
            self._wait_for_active_conns(0, timeout=2.0)
        finally:
            if s1 is not None:
                try:
                    s1.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()

        # Test 2: stalled partial client frame times out after WS_WRITE_TIMEOUT and releases slot
        httpd2 = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port2 = httpd2.server_address[1]
        t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        t2.start()
        try:
            s2, b2 = _ws_connect(port2, self.token)
            _ws_recv_frame(s2, b2, timeout=2.0)
            # Send only the first byte of a PING frame and stall
            s2.sendall(b"\x89")
            self._wait_for_active_conns(0, timeout=2.0)
        finally:
            if s2 is not None:
                try:
                    s2.close()
                except Exception:
                    pass
            httpd2.shutdown()
            httpd2.server_close()


if __name__ == "__main__":
    unittest.main()
