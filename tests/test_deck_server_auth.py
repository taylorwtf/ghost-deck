#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck bearer-token auth, Host/Origin validation, and localhost binding."""

import base64
import contextlib
import http.client
import io
import json
import os
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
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
            "/map/apartment-map.js",
            "/ham/api/states",
            "/ws",
        ]
        for path in endpoints:
            code, _, _ = self._request("GET", path)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated GET {path}, got {code}")

    def test_loopback_direct_map_and_map_slash_bootstrap_token(self):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/map")
            resp = conn.getresponse()
            resp.read()
            hdrs = dict(resp.getheaders())
            self.assertEqual(resp.status, 302)
            self.assertEqual(hdrs.get("Location"), "/map/?kiosk=1")
            cookie = hdrs.get("Set-Cookie", "")
            self.assertIn(f"deck_token={self.token}", cookie)
            self.assertIn("SameSite=Strict", cookie)
        finally:
            conn.close()

        code, body, hdrs = self._request("GET", "/map/")
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.token}">'.encode("utf-8"), body)
        cookie = hdrs.get("Set-Cookie", "")
        self.assertIn(f"deck_token={self.token}", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_non_loopback_unauth_map_and_ham_return_401(self):
        orig_loopback = deck_server.H._client_is_loopback
        try:
            deck_server.H._client_is_loopback = lambda self: False
            for path in ("/map", "/map/", "/map/apartment-map.js", "/ham/api/states"):
                code, body, hdrs = self._request(
                    "GET",
                    path,
                    headers={"X-Forwarded-For": "127.0.0.1"},
                )
                self.assertEqual(code, 401, f"Expected 401 for unauthenticated LAN GET {path}, got {code}")
                self.assertNotIn(self.token.encode("utf-8"), body)
                self.assertNotIn("deck_token=", hdrs.get("Set-Cookie", ""))
        finally:
            deck_server.H._client_is_loopback = orig_loopback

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

    def _request_no_redirect(self, method, path, body=None, headers=None):
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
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
            with opener.open(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_query_token_rejected_on_http_get_and_post(self):
        for param in ("deck_token", "token"):
            code, _, _ = self._request("GET", f"/api/meta?{param}={self.token}")
            self.assertEqual(code, 401, f"Expected 401 for GET /api/meta?{param}=..., got {code}")

            code, _, _ = self._request(
                "POST",
                f"/api/action?{param}={self.token}",
                body={"action": "watch_add", "key": f"inert-query-token-{param}"},
                headers={"Origin": self.base_url},
            )
            self.assertEqual(code, 401, f"Expected 401 for POST /api/action?{param}=..., got {code}")

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key FROM watch").fetchall()
        conn.close()
        self.assertEqual(rows, [])

        # Cookie auth must continue working on both GET and POST
        cookie_hdr = {"Cookie": f"deck_token={self.token}"}
        code, _, _ = self._request("GET", "/api/meta", headers=cookie_hdr)
        self.assertEqual(code, 200)
        code, body, _ = self._request(
            "POST",
            "/api/action",
            body={"action": "watch_add", "key": "cookie-auth-ok"},
            headers={"Cookie": f"deck_token={self.token}", "Origin": self.base_url},
        )
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_set_cookie_includes_httponly_and_conditional_secure(self):
        # Plain loopback HTTP: HttpOnly + SameSite=Strict, no Secure
        code, _, idx_hdrs = self._request("GET", "/")
        self.assertEqual(code, 200)
        idx_cookie = idx_hdrs.get("Set-Cookie", "")
        self.assertIn(f"deck_token={self.token}", idx_cookie)
        self.assertIn("HttpOnly", idx_cookie)
        self.assertIn("SameSite=Strict", idx_cookie)
        self.assertNotIn("Secure", idx_cookie)

        code, _, map_hdrs = self._request_no_redirect(
            "GET", "/map", headers={"Authorization": f"Bearer {self.token}"}
        )
        self.assertEqual(code, 302)
        map_cookie = map_hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", map_cookie)
        self.assertIn("SameSite=Strict", map_cookie)
        self.assertNotIn("Secure", map_cookie)

        code, _, map_sub_hdrs = self._request(
            "GET", "/map/?kiosk=1", headers={"Authorization": f"Bearer {self.token}"}
        )
        self.assertEqual(code, 200)
        map_sub_cookie = map_sub_hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", map_sub_cookie)
        self.assertIn("SameSite=Strict", map_sub_cookie)
        self.assertNotIn("Secure", map_sub_cookie)

        # Trusted loopback proxy with X-Forwarded-Proto: https -> includes Secure
        xfp_hdrs = {"X-Forwarded-Proto": "https"}
        code, _, idx_https_hdrs = self._request("GET", "/", headers=xfp_hdrs)
        self.assertEqual(code, 200)
        idx_https_cookie = idx_https_hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", idx_https_cookie)
        self.assertIn("SameSite=Strict", idx_https_cookie)
        self.assertIn("Secure", idx_https_cookie)

        code, _, map_https_hdrs = self._request_no_redirect(
            "GET",
            "/map",
            headers={"Authorization": f"Bearer {self.token}", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(code, 302)
        self.assertIn("HttpOnly", map_https_hdrs.get("Set-Cookie", ""))
        self.assertIn("Secure", map_https_hdrs.get("Set-Cookie", ""))

        code, _, map_sub_https_hdrs = self._request(
            "GET",
            "/map/?kiosk=1",
            headers={"Authorization": f"Bearer {self.token}", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", map_sub_https_hdrs.get("Set-Cookie", ""))
        self.assertIn("Secure", map_sub_https_hdrs.get("Set-Cookie", ""))

        # Untrusted non-loopback peer sending X-Forwarded-Proto: https -> must not emit Secure
        orig_loopback = deck_server.H._client_is_loopback
        try:
            deck_server.H._client_is_loopback = lambda self: False
            code, _, remote_hdrs = self._request(
                "GET",
                "/",
                headers={"Authorization": f"Bearer {self.token}", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(code, 200)
            remote_cookie = remote_hdrs.get("Set-Cookie", "")
            self.assertIn("HttpOnly", remote_cookie)
            self.assertNotIn("Secure", remote_cookie)
        finally:
            deck_server.H._client_is_loopback = orig_loopback

        # Direct TLS socket -> emits Secure regardless of client IP
        handler = deck_server.H.__new__(deck_server.H)
        handler.connection = mock.MagicMock(spec=ssl.SSLSocket)
        handler.headers = {}
        handler.client_address = ("198.51.100.10", 54321)
        tls_cookie = handler._format_auth_cookie(self.token)
        self.assertIn("HttpOnly", tls_cookie)
        self.assertIn("SameSite=Strict", tls_cookie)
        self.assertIn("Secure", tls_cookie)

    def test_index_html_exportfile_links_omit_query_token(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn("/api/exportfile?dir=", html_src)
        self.assertNotIn("&deck_token=", html_src)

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

    def test_unauth_unique_user_agents_do_not_grow_state_or_stdout(self):
        deck_server.STATE.pop("_uas", None)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for i in range(300):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/nonexistent",
                        headers={
                            "Host": f"127.0.0.1:{self.port}",
                            "User-Agent": f"ua-canary-{i}",
                        },
                    )
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 404)
                finally:
                    conn.close()
        self.assertIsNone(deck_server.STATE.get("_uas"))
        self.assertNotIn("WEBVIEW-UA", buf.getvalue())

    def test_concurrent_unique_user_agents_no_mutation_errors(self):
        deck_server.STATE.pop("_uas", None)
        errors = []

        def worker(worker_id):
            try:
                for i in range(40):
                    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                    try:
                        conn.request(
                            "GET",
                            "/nonexistent",
                            headers={
                                "Host": f"127.0.0.1:{self.port}",
                                "User-Agent": f"concurrent-ua-{worker_id}-{i}",
                            },
                        )
                        resp = conn.getresponse()
                        resp.read()
                        if resp.status != 404:
                            errors.append(f"unexpected status {resp.status}")
                    finally:
                        conn.close()
            except Exception as exc:
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertIsNone(deck_server.STATE.get("_uas"))

    def test_kiosk_user_agent_updates_last_kiosk_ts(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        try:
            deck_server.LAST_KIOSK_TS[0] = 0.0

            # Missing User-Agent header should not error or update LAST_KIOSK_TS
            raw_no_ua = f"GET /nonexistent HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n"
            resp = self._raw_http(raw_no_ua)
            self.assertTrue(resp.startswith(b"HTTP/1.0 404") or resp.startswith(b"HTTP/1.1 404"), resp[:80])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Empty and non-kiosk User-Agent headers should not update LAST_KIOSK_TS
            for ua in ("", "Mozilla/5.0 (X11; Linux x86_64)"):
                code, _, _ = self._request("GET", "/nonexistent", headers={"User-Agent": ua})
                self.assertEqual(code, 404)
                self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Kiosk User-Agent containing "wv" should update LAST_KIOSK_TS
            before_wv = time.time()
            code, _, _ = self._request("GET", "/nonexistent", headers={"User-Agent": "Mozilla/5.0 (Linux; Android 10; wv)"})
            self.assertEqual(code, 404)
            self.assertGreaterEqual(deck_server.LAST_KIOSK_TS[0], before_wv)

            # Kiosk User-Agent containing "deckkiosk" should update LAST_KIOSK_TS
            deck_server.LAST_KIOSK_TS[0] = 0.0
            before_kiosk = time.time()
            code, _, _ = self._request("GET", "/nonexistent", headers={"User-Agent": "deckkiosk/1.0"})
            self.assertEqual(code, 404)
            self.assertGreaterEqual(deck_server.LAST_KIOSK_TS[0], before_kiosk)
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts


if __name__ == "__main__":
    unittest.main()
