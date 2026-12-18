#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck bearer-token auth, Host/Origin validation, and localhost binding."""

import base64
import hashlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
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


class TestDeckServerAuth(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        with open(os.path.join(self.ring_dir, "sample.pcap"), "wb") as fh:
            fh.write(b"PCAPDATA")

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-high-entropy-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, dict):
                data = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            else:
                data = body
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _raw_http(self, raw_request):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_request.encode("utf-8"))
            sock.settimeout(2)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\r\n\r\n" in b"".join(chunks):
                        break
            except socket.timeout:
                pass
            return b"".join(chunks)

    def test_default_bind_host_is_loopback(self):
        orig = os.environ.pop("DECK_BIND_HOST", None)
        try:
            self.assertEqual(deck_server.get_bind_host(), "127.0.0.1")
            os.environ["DECK_BIND_HOST"] = "192.168.0.55"
            self.assertEqual(deck_server.get_bind_host(), "192.168.0.55")
        finally:
            if orig is not None:
                os.environ["DECK_BIND_HOST"] = orig
            else:
                os.environ.pop("DECK_BIND_HOST", None)

    def test_loopback_auto_provisions_0600_token(self):
        tf = os.path.join(self.tmpdir, "auto_token")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            tok = deck_server.init_auth_token(bind_host="127.0.0.1", token_file=tf)
            self.assertGreaterEqual(len(tok), 32)
            self.assertTrue(os.path.isfile(tf))
            mode = stat.S_IMODE(os.stat(tf).st_mode)
            self.assertEqual(mode, 0o600)
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_non_loopback_fails_closed_without_token(self):
        missing_tf = os.path.join(self.tmpdir, "does_not_exist_token")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="0.0.0.0", token_file=missing_tf)
            self.assertFalse(os.path.exists(missing_tf))
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_non_loopback_fails_closed_with_empty_token_file(self):
        empty_tf = os.path.join(self.tmpdir, "empty_token")
        with open(empty_tf, "w", encoding="utf-8") as fh:
            fh.write("   \n")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="0.0.0.0", token_file=empty_tf)
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_unauth_post_verification_check_and_db_unchanged(self):
        """Exact verification check from the task spec."""
        payload = json.dumps({"action": "watch_add", "key": "audit-marker-unauth"}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key FROM watch").fetchall()
        conn.close()
        self.assertEqual(rows, [])

    def test_unauth_posts_return_401(self):
        endpoints = [
            ("/api/action", {"action": "watch_add", "key": "unauth-k"}),
            ("/api/operator/select", {"name": "HACKED"}),
            ("/api/operator/generate", {"prompt": "test"}),
            ("/api/ack", {"id": "a1", "state": "ACK"}),
            ("/api/verify", {"name": "sample.pcap", "sha": "abc"}),
            ("/ham/api/states", {"state": "on"}),
        ]
        for path, body in endpoints:
            code, _, _ = self._request("POST", path, body=body)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated POST {path}, got {code}")
        self.assertFalse(os.path.exists(self.acks_file))

    def test_unauth_gets_return_401(self):
        endpoints = [
            "/api/meta",
            "/api/telemetry",
            "/api/logs",
            "/api/export/wifi",
            "/api/export/geojson",
            "/api/stage2",
            "/ring/sample.pcap",
            "/map",
            "/map/",
            "/map/apartment-map.js",
            "/ham/api/states",
            "/ws",
        ]
        for path in endpoints:
            code, _, _ = self._request("GET", path)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated GET {path}, got {code}")

    def test_wrong_token_returns_401(self):
        code, _, _ = self._request(
            "GET",
            "/api/meta",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(code, 401)

    def test_mismatched_origin_on_post_returns_403(self):
        # Both with and without a valid token, mismatched Origin must return 403
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "https://evil.example", "Authorization": f"Bearer {self.token}"},
            {"Origin": "null", "Authorization": f"Bearer {self.token}"},
            {"Origin": f"http://127.0.0.1:{self.port + 1}", "Authorization": f"Bearer {self.token}"},
        ):
            code, _, _ = self._request("POST", "/api/action", body={"action": "watch_add", "key": "csrf"}, headers=headers)
            self.assertEqual(code, 403, f"Expected 403 for headers={headers}, got {code}")

    def test_mismatched_origin_on_ws_returns_403(self):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        raw = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://evil.example\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 403") or resp.startswith(b"HTTP/1.1 403"), resp[:80])

    def test_dns_rebinding_host_header_returns_403(self):
        raw = (
            f"GET /api/meta HTTP/1.1\r\n"
            f"Host: attacker.rebind.example:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 403") or resp.startswith(b"HTTP/1.1 403"), resp[:80])

    def test_authenticated_api_and_action_succeed(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        code, body, _ = self._request("POST", "/api/action", body={"action": "watch_add", "key": "legit-key"}, headers=hdrs)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

        code, body, _ = self._request("GET", "/api/meta", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(code, 200)
        self.assertIn("legit-key", json.loads(body)["watch"])

        code, body, _ = self._request("GET", "/ring/sample.pcap", headers={"X-Deck-Token": self.token})
        self.assertEqual(code, 200)
        self.assertEqual(body, b"PCAPDATA")

    def test_authenticated_ws_upgrade_succeeds(self):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        raw = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 101") or resp.startswith(b"HTTP/1.1 101"), resp[:120])

    def test_do_action_direct_call_requires_token(self):
        res = deck_server.do_action({"action": "watch_add", "key": "direct-unauth"})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("err"), "unauthorized")
        res_ok = deck_server.do_action({"action": "watch_add", "key": "direct-auth"}, auth_token=self.token)
        self.assertTrue(res_ok.get("ok"))

    def test_loopback_index_injects_token_for_kiosk(self):
        code, body, hdrs = self._request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.token}">'.encode("utf-8"), body)
        self.assertIn(f"deck_token={self.token}", hdrs.get("Set-Cookie", ""))

    def test_non_loopback_index_does_not_leak_token(self):
        orig_loopback = deck_server.H._client_is_loopback
        try:
            deck_server.H._client_is_loopback = lambda self: False
            code, body, hdrs = self._request("GET", "/")
            self.assertEqual(code, 200)
            self.assertNotIn(self.token.encode("utf-8"), body)
            self.assertNotIn("deck_token=", hdrs.get("Set-Cookie", ""))
        finally:
            deck_server.H._client_is_loopback = orig_loopback

    def test_authenticated_map_routes_succeed(self):
        code, body, hdrs = self._request(
            "GET",
            "/map/?kiosk=1",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.token}">'.encode("utf-8"), body)
        code, body, _ = self._request(
            "GET",
            "/map/apartment-map.js",
            headers={"X-Deck-Token": self.token},
        )
        self.assertEqual(code, 200)
        self.assertGreater(len(body), 100)

    def test_subprocess_refuses_non_loopback_without_token(self):
        env = dict(os.environ)
        env.pop("DECK_AUTH_TOKEN", None)
        env["DECK_BIND_HOST"] = "0.0.0.0"
        env["DECK_PORT"] = "0"
        env["DECK_TOKEN_FILE"] = os.path.join(self.tmpdir, "nonexistent_subprocess_token")
        proc = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_server.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("AUTH INIT FAILED", proc.stderr)

    def test_vault_verify_confines_paths_and_blocks_traversal(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        canary_path = os.path.join(self.tmpdir, "outside_canary.txt")
        canary_bytes = b"vault-traversal-canary\n"
        with open(canary_path, "wb") as fh:
            fh.write(canary_bytes)
        canary_sha = hashlib.sha256(canary_bytes).hexdigest()

        # Relative traversal and absolute path must not disclose canary_sha
        for bad_name in (
            "../outside_canary.txt",
            canary_path,
            "",
            ".",
            "..",
            "sub/sample.pcap",
            "sub\\sample.pcap",
            "sample.pcap\x00.txt",
        ):
            code, body, _ = self._request(
                "POST",
                "/api/verify",
                body={"name": bad_name, "sha": ""},
                headers=hdrs,
            )
            self.assertEqual(code, 200, f"Unexpected status for {bad_name!r}")
            res = json.loads(body)
            self.assertFalse(res.get("ok"), f"Expected ok=False for {bad_name!r}, got {res}")
            self.assertEqual(res.get("err"), "invalid_name", f"Expected invalid_name for {bad_name!r}, got {res}")
            self.assertNotIn(canary_sha, body.decode("utf-8"))

        # Symlink inside RING_DIR pointing outside RING_DIR must be rejected
        escape_link = os.path.join(self.ring_dir, "escape.pcap")
        os.symlink(canary_path, escape_link)
        code, body, _ = self._request(
            "POST",
            "/api/verify",
            body={"name": "escape.pcap", "sha": canary_sha},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("err"), "missing")
        self.assertNotIn(canary_sha, body.decode("utf-8"))

        # Control request for valid file inside RING_DIR must succeed
        legit_sha = hashlib.sha256(b"PCAPDATA").hexdigest()
        legit_md5 = hashlib.md5(b"PCAPDATA").hexdigest()
        for expect in (legit_sha, legit_sha[:32], legit_md5):
            code, body, _ = self._request(
                "POST",
                "/api/verify",
                body={"name": "sample.pcap", "sha": expect},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            res = json.loads(body)
            self.assertTrue(res.get("ok"), f"Expected ok=True for expect={expect!r}, got {res}")
            self.assertEqual(res.get("sha"), legit_sha)
            self.assertEqual(res.get("name"), "sample.pcap")

        # Non-ASCII expect value should return ok=False without error
        code, body, _ = self._request(
            "POST",
            "/api/verify",
            body={"name": "sample.pcap", "sha": "café"},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("sha"), legit_sha)

    def test_vault_verify_usb_ring_streaming_and_non_regular_files(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        # Multi-chunk (> 64 KiB) file in USB_RING
        big_data = (b"0123456789abcdef" * 8192) + b"tail-bytes"
        big_path = os.path.join(self.usb_ring_dir, "usb_capture.pcap")
        with open(big_path, "wb") as fh:
            fh.write(big_data)
        big_sha = hashlib.sha256(big_data).hexdigest()

        code, body, _ = self._request(
            "POST",
            "/api/verify",
            body={"name": "usb_capture.pcap", "sha": big_sha},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("sha"), big_sha)

        # Subdirectory and FIFO inside RING_DIR must be rejected without hanging
        subdir = os.path.join(self.ring_dir, "nested_dir")
        os.makedirs(subdir, exist_ok=True)
        fifo_path = os.path.join(self.ring_dir, "pipe.pcap")
        os.mkfifo(fifo_path)
        for non_reg in ("nested_dir", "pipe.pcap"):
            code, body, _ = self._request(
                "POST",
                "/api/verify",
                body={"name": non_reg, "sha": ""},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            res = json.loads(body)
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("err"), "missing")


if __name__ == "__main__":
    unittest.main()
