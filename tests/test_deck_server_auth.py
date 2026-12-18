#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck bearer-token auth, Host/Origin validation, and localhost binding."""

import base64
import json
import os
import shutil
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
        os.makedirs(self.ring_dir, exist_ok=True)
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
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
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


class TestStaticRoutesHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_static_test_")
        self.deck_dir = os.path.join(self.tmpdir, "deck")
        self.assets_dir = os.path.join(self.deck_dir, "assets")
        self.fonts_dir = os.path.join(self.deck_dir, "fonts")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        for d in (self.assets_dir, self.fonts_dir, self.ring_dir, self.usb_ring_dir):
            os.makedirs(d, exist_ok=True)

        # Sensitive metadata inside assets/ that must never be served statically
        with open(os.path.join(self.assets_dir, "active.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "grok_1", "prompt": "canary-operator-prompt-marker"}, fh)

        # Regular allowed static files
        with open(os.path.join(self.assets_dir, "sample.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nPNGDATA")
        with open(os.path.join(self.assets_dir, "sample.mp4"), "wb") as fh:
            fh.write(b"0123456789ABCDEF")
        with open(os.path.join(self.fonts_dir, "test.woff2"), "wb") as fh:
            fh.write(b"wOF2FONTDATA")
        with open(os.path.join(self.fonts_dir, "secret.txt"), "wb") as fh:
            fh.write(b"NOT-A-FONT")
        with open(os.path.join(self.ring_dir, "sample.pcap"), "wb") as fh:
            fh.write(b"RINGPCAPDATA")
        with open(os.path.join(self.usb_ring_dir, "usb_sample.pcap"), "wb") as fh:
            fh.write(b"USBRINGPCAPDATA")

        # Out-of-root canary file and symlinks into each static root
        self.outside_file = os.path.join(self.tmpdir, "outside_secret.txt")
        with open(self.outside_file, "wb") as fh:
            fh.write(b"SYMLINK-CANARY-OUTSIDE-ROOT")
        os.symlink(self.outside_file, os.path.join(self.assets_dir, "link.png"))
        os.symlink(self.outside_file, os.path.join(self.fonts_dir, "link.woff2"))
        os.symlink(self.outside_file, os.path.join(self.ring_dir, "link.pcap"))
        os.symlink(self.outside_file, os.path.join(self.usb_ring_dir, "link.pcap"))

        # In-root symlink and broken symlinks
        os.symlink(os.path.join(self.assets_dir, "sample.png"), os.path.join(self.assets_dir, "inroot_link.png"))
        os.symlink(os.path.join(self.tmpdir, "missing_target"), os.path.join(self.assets_dir, "broken.png"))
        os.symlink(os.path.join(self.tmpdir, "missing_target"), os.path.join(self.fonts_dir, "broken.woff2"))
        os.symlink(os.path.join(self.tmpdir, "missing_target"), os.path.join(self.ring_dir, "broken.pcap"))

        # Subdirectories inside static roots
        os.makedirs(os.path.join(self.assets_dir, "subdir"), exist_ok=True)
        with open(os.path.join(self.assets_dir, "subdir", "nested.png"), "wb") as fh:
            fh.write(b"NESTEDPNG")
        os.makedirs(os.path.join(self.fonts_dir, "subdir"), exist_ok=True)
        os.makedirs(os.path.join(self.ring_dir, "subdir"), exist_ok=True)

        self.token = "test-static-hardening-token-0123456789abcdef"
        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.DECK_DIR = self.deck_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, headers=None):
        req = urllib.request.Request(self.base_url + path, headers=dict(headers or {}), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

    def test_active_json_blocked_unauthenticated_and_authenticated(self):
        for hdrs in ({}, {"Authorization": f"Bearer {self.token}"}):
            st, body, _ = self._get("/assets/active.json", headers=hdrs)
            self.assertIn(st, (401, 403, 404))
            self.assertNotIn(b"canary-operator-prompt-marker", body)

    def test_assets_range_response_headers_full_and_partial(self):
        st, body, hdrs = self._get("/assets/sample.png", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(st, 200)
        self.assertEqual(body, b"\x89PNG\r\n\x1a\nPNGDATA")
        self.assertEqual(hdrs.get("x-content-type-options", "").lower(), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options", "").upper(), "SAMEORIGIN")
        self.assertEqual(hdrs.get("cache-control", ""), "private, max-age=3600")

        # Partial range request on mp4 video
        st2, body2, hdrs2 = self._get("/assets/sample.mp4", headers={"Range": "bytes=0-3"})
        self.assertEqual(st2, 206)
        self.assertEqual(body2, b"0123")
        self.assertEqual(hdrs2.get("content-range"), "bytes 0-3/16")
        self.assertEqual(hdrs2.get("x-content-type-options", "").lower(), "nosniff")
        self.assertEqual(hdrs2.get("x-frame-options", "").upper(), "SAMEORIGIN")
        self.assertEqual(hdrs2.get("cache-control", ""), "private, max-age=3600")

    def test_symlinks_rejected_across_static_routes(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        cases = [
            ("/assets/link.png", {}),
            ("/assets/inroot_link.png", {}),
            ("/fonts/link.woff2", {}),
            ("/ring/link.pcap", auth),
            ("/ring/usb__link.pcap", auth),
        ]
        for route, hdrs in cases:
            st, body, _ = self._get(route, headers=hdrs)
            self.assertIn(st, (401, 403, 404), f"Expected rejection for {route}, got {st}")
            self.assertNotIn(b"SYMLINK-CANARY-OUTSIDE-ROOT", body)

    def test_broken_symlinks_subdirectories_and_non_font_extensions_return_404(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        cases = [
            ("/assets/broken.png", {}),
            ("/fonts/broken.woff2", {}),
            ("/ring/broken.pcap", auth),
            ("/assets/subdir", {}),
            ("/assets/subdir/nested.png", {}),
            ("/fonts/subdir", {}),
            ("/ring/subdir", auth),
            ("/fonts/secret.txt", {}),
            ("/assets/%2e%2e/outside_secret.txt", {}),
            ("/ring/usb__", auth),
        ]
        for route, hdrs in cases:
            st, body, _ = self._get(route, headers=hdrs)
            self.assertEqual(st, 404, f"Expected 404 for {route}, got {st}")
            self.assertNotIn(b"SYMLINK-CANARY-OUTSIDE-ROOT", body)
            self.assertNotIn(b"NOT-A-FONT", body)

    def test_missing_base_directories_return_404(self):
        shutil.rmtree(self.assets_dir)
        shutil.rmtree(self.fonts_dir)
        shutil.rmtree(self.ring_dir)
        shutil.rmtree(self.usb_ring_dir)
        auth = {"Authorization": f"Bearer {self.token}"}
        for route, hdrs in (
            ("/assets/sample.png", {}),
            ("/fonts/test.woff2", {}),
            ("/ring/sample.pcap", auth),
            ("/ring/usb__usb_sample.pcap", auth),
        ):
            st, _, _ = self._get(route, headers=hdrs)
            self.assertEqual(st, 404, f"Expected 404 when base dir missing for {route}, got {st}")

    def test_valid_fonts_and_ring_files_continue_to_work(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        st, body, hdrs = self._get("/fonts/test.woff2")
        self.assertEqual(st, 200)
        self.assertEqual(body, b"wOF2FONTDATA")
        self.assertEqual(hdrs.get("content-type"), "font/woff2")
        self.assertEqual(hdrs.get("x-content-type-options", "").lower(), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options", "").upper(), "SAMEORIGIN")

        st, body, _ = self._get("/ring/sample.pcap", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(body, b"RINGPCAPDATA")

        st, body, _ = self._get("/ring/usb__usb_sample.pcap", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(body, b"USBRINGPCAPDATA")


if __name__ == "__main__":
    unittest.main()
