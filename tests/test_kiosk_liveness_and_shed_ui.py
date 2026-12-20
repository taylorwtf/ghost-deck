#!/usr/bin/env python3
"""Tests for WebSocket kiosk liveness tracking and shed_ui load-shedding guards."""

import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402


def _ws_handshake(port, token=None, user_agent=None, origin=None):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    path = f"/ws?token={token}" if token is not None else "/ws"
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        f"Origin: {origin if origin is not None else f'http://127.0.0.1:{port}'}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    if user_agent is not None:
        lines.append(f"User-Agent: {user_agent}")
    req = "\r\n".join(lines) + "\r\n\r\n"
    sock.sendall(req.encode("utf-8"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    if b"\r\n\r\n" in buf:
        head, rest = buf.split(b"\r\n\r\n", 1)
    else:
        head, rest = buf, b""
    status_line = head.split(b"\r\n", 1)[0]
    return sock, status_line, bytearray(rest)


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


class _StopWatchLoop(Exception):
    pass


class TestWebSocketKioskLiveness(unittest.TestCase):
    def setUp(self):
        self.token = "ws-kiosk-liveness-token-0123456789abcdef"
        self._orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "LAST_KIOSK_TS": deck_server.LAST_KIOSK_TS[0],
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "get_s2_snapshot": deck_server.get_s2_snapshot,
        }
        deck_server.AUTH_TOKEN = self.token
        deck_server.LAST_KIOSK_TS[0] = 0.0
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 0.15

        self.snapshot_payload = [b'{"snap":1}', "hash-1"]

        def fake_snapshot():
            return self.snapshot_payload[0], self.snapshot_payload[1]

        deck_server.get_s2_snapshot = fake_snapshot

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.AUTH_TOKEN = self._orig["AUTH_TOKEN"]
        deck_server.LAST_KIOSK_TS[0] = self._orig["LAST_KIOSK_TS"]
        deck_server.WS_POLL_INTERVAL = self._orig["WS_POLL_INTERVAL"]
        deck_server.WS_HEARTBEAT_INTERVAL = self._orig["WS_HEARTBEAT_INTERVAL"]
        deck_server.get_s2_snapshot = self._orig["get_s2_snapshot"]

    def test_kiosk_ws_updates_liveness_on_handshake_snapshot_and_heartbeat(self):
        for ua in ("Mozilla/5.0 (Linux; Android 10; wv)", "deckkiosk/1.0"):
            with self.subTest(ua=ua):
                deck_server.LAST_KIOSK_TS[0] = 0.0
                before = time.time()
                sock, status, buf = _ws_handshake(self.port, token=self.token, user_agent=ua)
                try:
                    self.assertIn(b"101 ", status)
                    # Receive initial snapshot frame
                    _, frame1 = _ws_recv_frame(sock, buf, timeout=2.0)
                    self.assertEqual(json.loads(frame1.decode("utf-8")), {"snap": 1})
                    ts_after_snap = deck_server.LAST_KIOSK_TS[0]
                    self.assertGreaterEqual(ts_after_snap, before)

                    # Force timestamp back so we can prove heartbeat updates it again
                    deck_server.LAST_KIOSK_TS[0] = 1.0
                    _, frame2 = _ws_recv_frame(sock, buf, timeout=2.0)
                    hb = json.loads(frame2.decode("utf-8"))
                    self.assertTrue(hb.get("hb"))
                    ts_after_hb = deck_server.LAST_KIOSK_TS[0]
                    self.assertGreater(ts_after_hb, 1.0)
                    self.assertGreaterEqual(ts_after_hb, before)

                    # Force timestamp back and change snapshot hash to prove snapshot send updates it
                    deck_server.LAST_KIOSK_TS[0] = 2.0
                    self.snapshot_payload[0] = b'{"snap":2}'
                    self.snapshot_payload[1] = "hash-2"
                    _, frame3 = _ws_recv_frame(sock, buf, timeout=2.0)
                    self.assertEqual(json.loads(frame3.decode("utf-8")), {"snap": 2})
                    self.assertGreater(deck_server.LAST_KIOSK_TS[0], 2.0)
                    # Reset payload for next subtest
                    self.snapshot_payload[0] = b'{"snap":1}'
                    self.snapshot_payload[1] = "hash-1"
                finally:
                    sock.close()

    def test_non_kiosk_and_missing_ua_ws_do_not_update_liveness(self):
        for ua in (None, "", "Mozilla/5.0 (X11; Linux x86_64)"):
            with self.subTest(ua=ua):
                deck_server.LAST_KIOSK_TS[0] = 0.0
                sock, status, buf = _ws_handshake(self.port, token=self.token, user_agent=ua)
                try:
                    self.assertIn(b"101 ", status)
                    _, frame1 = _ws_recv_frame(sock, buf, timeout=2.0)
                    self.assertEqual(json.loads(frame1.decode("utf-8")), {"snap": 1})
                    _, frame2 = _ws_recv_frame(sock, buf, timeout=2.0)
                    self.assertTrue(json.loads(frame2.decode("utf-8")).get("hb"))
                    self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)
                finally:
                    sock.close()

    def test_unauthenticated_or_bad_origin_ws_does_not_update_liveness(self):
        deck_server.LAST_KIOSK_TS[0] = 0.0
        sock, status, _ = _ws_handshake(
            self.port,
            token="wrong-token",
            user_agent="deckkiosk/1.0",
        )
        try:
            self.assertIn(b"401 ", status)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)
        finally:
            sock.close()

        sock2, status2, _ = _ws_handshake(
            self.port,
            token=self.token,
            user_agent="Mozilla/5.0 (Linux; Android 10; wv)",
            origin="http://evil.example",
        )
        try:
            self.assertIn(b"403 ", status2)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)
        finally:
            sock2.close()


class TestKioskWatchLoopShedUI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.index_path = os.path.join(self.tmpdir.name, "index.html")
        with open(self.index_path, "w", encoding="utf-8") as fh:
            fh.write("<html>v1</html>")
        self.shed_flag = os.path.join(self.tmpdir.name, "shed_ui")

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_shed_flag = deck_server.SHED_UI_FLAG
        self._orig_ts = deck_server.LAST_KIOSK_TS[0]

        deck_server.DECK_DIR = self.tmpdir.name
        deck_server.SHED_UI_FLAG = self.shed_flag

    def tearDown(self):
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.SHED_UI_FLAG = self._orig_shed_flag
        deck_server.LAST_KIOSK_TS[0] = self._orig_ts

    def test_shed_ui_blocks_silence_and_hot_reload_restarts(self):
        with open(self.shed_flag, "w", encoding="utf-8") as fh:
            fh.write("")
        deck_server.LAST_KIOSK_TS[0] = time.time() - 600

        sleep_calls = 0

        def fake_sleep(sec):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1:
                # Mutate index.html mtime while shed_ui is active
                now = time.time() + 10
                os.utime(self.index_path, (now, now))
            if sleep_calls >= 3:
                raise _StopWatchLoop()

        with mock.patch.object(deck_server.subprocess, "run") as m_run, \
             mock.patch.object(deck_server.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(_StopWatchLoop):
                deck_server.kiosk_watch_loop()

        self.assertEqual(m_run.call_count, 0)

    def test_clearing_shed_ui_resets_liveness_and_syncs_mtime_then_resumes_timeout(self):
        # Clock starts at t=1000; LAST_KIOSK_TS is stale (t=500 -> 500s old)
        now = [1000.0]
        deck_server.LAST_KIOSK_TS[0] = 500.0
        os.utime(self.index_path, (900.0, 900.0))
        with open(self.shed_flag, "w", encoding="utf-8") as fh:
            fh.write("")

        cycle = [0]

        def fake_time():
            return now[0]

        def fake_sleep(sec):
            if sec == 2:
                return
            cycle[0] += 1
            if cycle[0] == 1:
                # Cycle 1 ran while shed_ui existed: modify index.html and clear shed_ui
                os.utime(self.index_path, (950.0, 950.0))
                os.unlink(self.shed_flag)
                now[0] = 1020.0
            elif cycle[0] == 2:
                # Cycle 2 was the recovery cycle: verify LAST_KIOSK_TS reset to 1020.0
                # Advance 100s (still within 300s grace window)
                now[0] = 1120.0
            elif cycle[0] == 3:
                # Cycle 3 ran inside grace window (no restart).
                # Advance past 300s silence threshold (1020 + 305 = 1325)
                now[0] = 1325.0
            elif cycle[0] == 4:
                # Cycle 4 should have triggered the normal 300s timeout restart
                raise _StopWatchLoop()

        run_cmds = []

        def fake_run(cmd, **kwargs):
            run_cmds.append(cmd)
            return mock.Mock(returncode=0)

        with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(deck_server.time, "time", side_effect=fake_time), \
             mock.patch.object(deck_server.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(_StopWatchLoop):
                deck_server.kiosk_watch_loop()

        # Exactly one restart sequence (4 commands) happened on cycle 4, none on cycles 1-3
        self.assertEqual(
            run_cmds,
            [
                ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                ["/system/bin/input", "keyevent", "224"],
                ["/system/bin/wm", "dismiss-keyguard"],
                ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
            ],
        )
        self.assertEqual(deck_server.LAST_KIOSK_TS[0], 1325.0)


class TestDeckSupervisorShedUI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.shed_flag = os.path.join(self.tmpdir.name, "shed_ui")
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)

        # Populate fake /proc with all core daemons running, but NO kiosk process
        for idx, rel in enumerate(deck_supervisor.CORE_DAEMON_REL, start=100):
            path = os.path.join(self.deck, rel)
            parent = os.path.dirname(path)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            os.chmod(path, 0o700)
            pdir = os.path.join(self.proc_root, str(idx))
            os.makedirs(pdir, exist_ok=True)
            with open(os.path.join(pdir, "cmdline"), "wb") as fh:
                fh.write(b"\x00".join([b"/usr/bin/python3", b"-u", path.encode("utf-8")]) + b"\x00")

    def test_supervisor_skips_kiosk_relaunch_when_shed_ui_present_and_resumes_when_removed(self):
        with open(self.shed_flag, "w", encoding="utf-8") as fh:
            fh.write("")

        refusal_state = {}
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy_ble.sh"),
                refusal_state=refusal_state,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                shed_ui_flag=self.shed_flag,
            )
            self.assertEqual(m_popen.call_count, 0)
            self.assertEqual(m_call.call_count, 0)

            # Remove shed_ui flag -> supervisor relaunches kiosk
            os.unlink(self.shed_flag)
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy_ble.sh"),
                refusal_state=refusal_state,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                shed_ui_flag=self.shed_flag,
            )
            self.assertEqual(m_call.call_count, 1)
            self.assertEqual(
                m_call.call_args[0][0],
                [deck_supervisor.AM_BIN, "start", "-n", deck_supervisor.KIOSK_ACTIVITY],
            )


if __name__ == "__main__":
    unittest.main()
