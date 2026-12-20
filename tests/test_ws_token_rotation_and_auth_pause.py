#!/usr/bin/env python3
"""Tests for WebSocket token rotation re-validation (close 4401) and client auth pause gate."""

import base64
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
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
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "TestAP", 6, 2437, -58, "WPA2", "TestVendor", now - 600, now - 5),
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


class TestWsTokenRotationServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_rot_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "LIVE", "wifi_networks": 1, "lte_cells": []}, fh)
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": [], "alerts": []}, fh)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token_v1 = "token-v1-0123456789abcdef01234567"
        self.token_v2 = "token-v2-fedcba9876543210fedcba98"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token_v1 + "\n")

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
        }

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token_v1
        deck_server.invalidate_s2_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ws_closes_with_4401_on_auth_token_rotation_within_poll_interval(self):
        # Verify with default WS_POLL_INTERVAL (2.0s) that close occurs within 2.5s
        deck_server.WS_POLL_INTERVAL = 2.0
        deck_server.WS_HEARTBEAT_INTERVAL = 0.5
        sock, buf = _ws_connect(self.port, self.token_v1)
        try:
            op1, payload1 = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op1, 1)
            msg1 = json.loads(payload1.decode("utf-8"))
            self.assertIn("state", msg1)

            # Rotate AUTH_TOKEN while stream is open
            rotated_at = time.monotonic()
            deck_server.AUTH_TOKEN = self.token_v2

            op2, payload2 = _ws_recv_frame(sock, buf, timeout=2.5)
            elapsed = time.monotonic() - rotated_at
            self.assertLessEqual(elapsed, 2.5)
            self.assertEqual(op2, 8, f"Expected close frame (opcode 8), got opcode {op2} payload={payload2!r}")
            self.assertEqual(len(payload2), 2)
            code = struct.unpack("!H", payload2)[0]
            self.assertEqual(code, 4401)

            # No further telemetry frames should arrive after close
            with self.assertRaises(EOFError):
                _ws_recv_frame(sock, buf, timeout=1.0)
        finally:
            sock.close()

    def test_ws_closes_with_4401_on_token_file_rotation(self):
        deck_server.AUTH_TOKEN = None
        deck_server.WS_POLL_INTERVAL = 0.25
        deck_server.WS_HEARTBEAT_INTERVAL = 0.1
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            sock, buf = _ws_connect(self.port, self.token_v1)
            try:
                op1, _ = _ws_recv_frame(sock, buf, timeout=2.0)
                self.assertEqual(op1, 1)

                # Rotate DECK_TOKEN_FILE on disk
                rotated_at = time.monotonic()
                with open(self.token_file, "w", encoding="utf-8") as fh:
                    fh.write(self.token_v2 + "\n")

                op2, payload2 = _ws_recv_frame(sock, buf, timeout=2.0)
                elapsed = time.monotonic() - rotated_at
                self.assertLessEqual(elapsed, 1.5)
                self.assertEqual(op2, 8)
                self.assertEqual(struct.unpack("!H", payload2)[0], 4401)
            finally:
                sock.close()
        finally:
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env


class TestClientAuthPauseAndRotationE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_e2e_auth_")
        cls.db_path = os.path.join(cls.tmpdir, "rf.db")
        _init_test_db(cls.db_path)

        cls.sent_dir = os.path.join(cls.tmpdir, "sent")
        os.makedirs(cls.sent_dir, exist_ok=True)
        with open(os.path.join(cls.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "LIVE", "wifi_networks": 1, "lte_cells": []}, fh)
        with open(os.path.join(cls.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        cls.ring_dir = os.path.join(cls.tmpdir, "ring")
        cls.usb_ring = os.path.join(cls.tmpdir, "usb_ring")
        os.makedirs(cls.ring_dir, exist_ok=True)
        os.makedirs(cls.usb_ring, exist_ok=True)

        cls.token_v1 = "e2e-token-v1-0123456789abcdef012345"
        cls.token_v2 = "e2e-token-v2-fedcba9876543210fedcba"

        cls._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "_client_is_loopback": deck_server.H._client_is_loopback,
        }

        deck_server.RFDB = cls.db_path
        deck_server.SENT = cls.sent_dir
        deck_server.RING_DIR = cls.ring_dir
        deck_server.USB_RING = cls.usb_ring
        deck_server.AUTH_TOKEN = cls.token_v1
        deck_server.WS_POLL_INTERVAL = 0.4
        deck_server.WS_HEARTBEAT_INTERVAL = 1.0
        # Simulate non-loopback remote client so '/' does not auto-inject <meta name="deck-token">
        deck_server.H._client_is_loopback = lambda self: False
        deck_server.invalidate_s2_cache()

        cls.request_log = []
        cls.request_lock = threading.Lock()

        class RecordingHandler(deck_server.H):
            def do_GET(self):
                with cls.request_lock:
                    cls.request_log.append((time.monotonic(), "GET", self.path))
                return super().do_GET()

            def do_POST(self):
                with cls.request_lock:
                    cls.request_log.append((time.monotonic(), "POST", self.path))
                return super().do_POST()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()
            for k, v in cls._orig.items():
                if k == "_client_is_loopback":
                    deck_server.H._client_is_loopback = v
                else:
                    setattr(deck_server, k, v)
            deck_server.invalidate_s2_cache()
            shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_inline_script_strict_es5(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
        self.assertTrue(scripts)
        acorn_bin = shutil.which("acorn")
        for script in scripts:
            if not script.strip():
                continue
            if acorn_bin:
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, f"ES5 syntax error: {proc.stderr}")

    def test_unauth_non_loopback_quiet_10s_and_enter_preserves_bootz(self):
        deck_server.AUTH_TOKEN = self.token_v1
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            page.goto(f"http://127.0.0.1:{self.port}/", wait_until="domcontentloaded")
            page.wait_for_selector("#deckAuthOverlay", timeout=5000)
            # Let any initial in-flight requests launched before overlay finish
            page.wait_for_timeout(300)

            mark_ts = time.monotonic()
            # Observe for 10 full seconds with #deckAuthOverlay open
            page.wait_for_timeout(10200)

            with self.request_lock:
                after_modal = [
                    (m, p)
                    for ts, m, p in self.request_log
                    if ts >= mark_ts
                ]

            watched = ("/ws", "/api/stage2", "/api/estate", "/api/meta", "/api/insights", "/api/hist", "/api/acks")
            offending = [
                (m, p)
                for m, p in after_modal
                if any(p == w or p.startswith(w + "?") for w in watched)
            ]
            self.assertEqual(offending, [], f"Expected zero requests during 10s auth pause, got: {offending}")

            state = page.evaluate(
                """
                () => ({
                    blocked: window.isDeckAuthBlocked && window.isDeckAuthBlocked(),
                    pollOn: window.pollOn || 0,
                    bootzPresent: !!document.getElementById("bootz"),
                })
                """
            )
            self.assertTrue(state["blocked"])
            self.assertEqual(state["pollOn"], 0)
            self.assertTrue(state["bootzPresent"])

            # Press Enter with empty input -> field error shown, #bootz remains attached
            inp = page.locator("#deckAuthInput")
            inp.focus()
            inp.press("Enter")
            page.wait_for_timeout(600)

            err_empty = page.locator("#deckAuthErr").inner_text()
            self.assertIn("required", err_empty.lower())
            self.assertTrue(page.evaluate('() => !!document.getElementById("bootz")'))

            # Press Enter with invalid token -> 401 field error shown, #bootz remains attached
            inp.fill("wrong-token-value")
            inp.press("Enter")
            page.wait_for_function(
                '() => (document.getElementById("deckAuthErr").textContent || "").indexOf("401") >= 0',
                timeout=5000,
            )
            page.wait_for_timeout(600)
            self.assertTrue(page.evaluate('() => !!document.getElementById("bootz")'))
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_ws_rotation_4401_triggers_auth_overlay_and_reauth_restores_ws(self):
        deck_server.AUTH_TOKEN = self.token_v1
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            # Bootstrap authenticated session via sessionStorage
            page.add_init_script(
                f'if (!sessionStorage.getItem("deck_token")) sessionStorage.setItem("deck_token", {json.dumps(self.token_v1)});'
            )
            page.goto(f"http://127.0.0.1:{self.port}/", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof lastMsg === 'number' && lastMsg > 0 && M && M.state", timeout=5000)
            self.assertFalse(page.evaluate("() => window.isDeckAuthBlocked()"))

            # Rotate active token on server -> WS must close with 4401 and open #deckAuthOverlay
            deck_server.AUTH_TOKEN = self.token_v2
            page.wait_for_selector("#deckAuthOverlay", timeout=3000)
            page.wait_for_timeout(300)

            # Confirm feeds are paused (zero retries/polling while modal is open)
            mark_ts = time.monotonic()
            page.wait_for_timeout(3200)
            with self.request_lock:
                after_rot = [
                    (m, p)
                    for ts, m, p in self.request_log
                    if ts >= mark_ts
                ]
            offending = [
                (m, p)
                for m, p in after_rot
                if p.startswith("/ws") or p.startswith("/api/")
            ]
            self.assertEqual(offending, [], f"Expected zero requests after WS 4401 pause, got: {offending}")
            self.assertEqual(page.evaluate("() => window.pollOn || 0"), 0)

            # Enter rotated token and press Enter -> verifies /api/meta, reloads, restores live WS
            inp = page.locator("#deckAuthInput")
            inp.fill(self.token_v2)
            with page.expect_navigation(wait_until="domcontentloaded", timeout=5000):
                inp.press("Enter")

            page.wait_for_function("() => typeof lastMsg === 'number' && lastMsg > 0 && M && M.state", timeout=5000)
            self.assertIsNone(page.query_selector("#deckAuthOverlay"))
            self.assertFalse(page.evaluate("() => window.isDeckAuthBlocked()"))
            self.assertEqual(
                page.evaluate('() => sessionStorage.getItem("deck_token")'),
                self.token_v2,
            )
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
