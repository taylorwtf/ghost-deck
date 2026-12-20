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
        self._orig_readf_base = deck_server.READF_BASE_DIR

        self.readf_base = os.path.join(self.tmpdir, "adb")
        self.edge_core_dir = os.path.join(self.readf_base, "edge-core")
        os.makedirs(self.edge_core_dir, exist_ok=True)

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.READF_BASE_DIR = self.readf_base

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
        deck_server.READF_BASE_DIR = self._orig_readf_base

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

    def test_readf_exact_allowlisted_files_succeed(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        payloads = {
            "lte_state.json": '{"cells": [1, 2]}',
            "decoded_cells.json": '{"decoded": true}',
            "decode_state.json": '{"status": "idle"}',
            "watchdog_state.json": '{"ok": 1}',
        }
        for fname, content in payloads.items():
            with open(os.path.join(self.edge_core_dir, fname), "w", encoding="utf-8") as fh:
                fh.write(content)

        for fname, content in payloads.items():
            for key in (f"edge-core/{fname}", f"/data/adb/edge-core/{fname}"):
                code, body, _ = self._request(
                    "POST",
                    "/api/action",
                    body={"action": "readf", "file": key},
                    headers=hdrs,
                )
                self.assertEqual(code, 200)
                data = json.loads(body)
                self.assertTrue(data["ok"], f"Expected ok=True for {key}, got {data}")
                self.assertEqual(data["head"], content)
                self.assertEqual(data["len"], len(content))

    def test_readf_bounds_large_file_read(self):
        large_content = "A" * 10000
        with open(os.path.join(self.edge_core_dir, "lte_state.json"), "w", encoding="utf-8") as fh:
            fh.write(large_content)
        res = deck_server.do_action(
            {"action": "readf", "file": "edge-core/lte_state.json"},
            auth_token=self.token,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["head"]), 900)
        self.assertEqual(res["head"], "A" * 900)
        self.assertEqual(res["len"], len(large_content))

    def test_readf_rejects_non_string_file_values(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        for bad_val in (None, 123, True, ["edge-core/lte_state.json"], {"file": "edge-core/lte_state.json"}):
            code, body, _ = self._request(
                "POST",
                "/api/action",
                body={"action": "readf", "file": bad_val},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), {"ok": False, "err": "not whitelisted"})

    def test_readf_rejects_substring_bypass_and_canary_symlink(self):
        """Regression test for CWE-22 substring allowlist bypass and symlink escape."""
        canary_marker = "INERT_CANARY_READF_BYPASS_7f3a9c\n"
        canary_path = os.path.join(self.tmpdir, "canary_target.txt")
        with open(canary_path, "w", encoding="utf-8") as fh:
            fh.write(canary_marker)

        # Attack 1: external path containing allowlisted substring (exact verification check from spec)
        ext_edge = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(ext_edge, exist_ok=True)
        ext_link = os.path.join(ext_edge, "lte_state.json")
        os.symlink(canary_path, ext_link)

        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        for bad_path in (
            ext_link,
            "/tmp/edge-core/lte_state.json",
            "/data/adb/edge-core/lte_state.json.bak",
            "prefix/edge-core/lte_state.json",
            "edge-core/lte_state.json/extra",
            "/data/adb/edge-core/../canary_target.txt",
        ):
            code, body, _ = self._request(
                "POST",
                "/api/action",
                body={"action": "readf", "file": bad_path},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertEqual(data, {"ok": False, "err": "not whitelisted"}, f"Bypass for {bad_path}: {data}")
            self.assertNotIn("INERT_CANARY_READF_BYPASS_7f3a9c", body.decode("utf-8"))

        # Attack 2: symlink placed inside allowlisted base dir pointing outside
        inside_escape_link = os.path.join(self.edge_core_dir, "lte_state.json")
        os.symlink(canary_path, inside_escape_link)
        for key in ("edge-core/lte_state.json", "/data/adb/edge-core/lte_state.json"):
            code, body, _ = self._request(
                "POST",
                "/api/action",
                body={"action": "readf", "file": key},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), {"ok": False, "err": "not whitelisted"})
            self.assertNotIn("INERT_CANARY_READF_BYPASS_7f3a9c", body.decode("utf-8"))

        # Attack 3: symlink inside allowlisted base dir pointing to another file inside base dir (O_NOFOLLOW)
        real_watchdog = os.path.join(self.edge_core_dir, "watchdog_state.json")
        with open(real_watchdog, "w", encoding="utf-8") as fh:
            fh.write('{"wd": true}')
        inside_same_dir_link = os.path.join(self.edge_core_dir, "decode_state.json")
        os.symlink(real_watchdog, inside_same_dir_link)
        code, body, _ = self._request(
            "POST",
            "/api/action",
            body={"action": "readf", "file": "edge-core/decode_state.json"},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"ok": False, "err": "not whitelisted"})

    def test_readf_rejects_directory_and_handles_missing_file_gracefully(self):
        # Directory at allowlisted filename must be rejected
        os.makedirs(os.path.join(self.edge_core_dir, "decoded_cells.json"), exist_ok=True)
        res_dir = deck_server.do_action(
            {"action": "readf", "file": "edge-core/decoded_cells.json"},
            auth_token=self.token,
        )
        self.assertEqual(res_dir, {"ok": False, "err": "not whitelisted"})

        # Missing allowlisted file must return clean error
        res_missing = deck_server.do_action(
            {"action": "readf", "file": "edge-core/watchdog_state.json"},
            auth_token=self.token,
        )
        self.assertFalse(res_missing["ok"])
        self.assertIn("err", res_missing)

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

    def test_query_token_rejected_on_http_routes_but_cookie_export_and_ws_succeed(self):
        orig_export_dir = deck_server.EXPORT_DIR
        export_dir = os.path.join(self.tmpdir, "export")
        bundle_dir = os.path.join(export_dir, "20261220_120000")
        os.makedirs(bundle_dir, exist_ok=True)
        csv_payload = b"bssid,ssid\naa:bb:cc:dd:ee:ff,ghost\n"
        with open(os.path.join(bundle_dir, "wifi.csv"), "wb") as fh:
            fh.write(csv_payload)
        with open(os.path.join(bundle_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"wifi": [1, "0" * 32]}, fh)

        deck_server.EXPORT_DIR = export_dir
        try:
            # Query-string deck_token must be rejected with 401 on protected GET routes
            code, _, _ = self._request(
                "GET",
                f"/api/exportfile?dir=20261220_120000&table=wifi&deck_token={self.token}",
            )
            self.assertEqual(code, 401)

            code, _, _ = self._request("GET", f"/api/exports?deck_token={self.token}")
            self.assertEqual(code, 401)

            # Query-string deck_token must be rejected with 401 on protected POST routes
            code, _, _ = self._request(
                "POST",
                f"/api/action?deck_token={self.token}",
                body={"action": "watch_add", "key": "query-token-rejected"},
                headers={"Origin": f"http://127.0.0.1:{self.port}"},
            )
            self.assertEqual(code, 401)

            conn = sqlite3.connect(self.db_path)
            rows = conn.execute("SELECT key FROM watch").fetchall()
            conn.close()
            self.assertEqual(rows, [])

            # Cookie-only authentication must still succeed for /api/exportfile downloads
            code, body, _ = self._request(
                "GET",
                "/api/exportfile?dir=20261220_120000&table=wifi",
                headers={"Cookie": f"deck_token={self.token}"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(body, csv_payload)

            # WebSocket upgrades must continue to accept ?token= query authentication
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
        finally:
            deck_server.EXPORT_DIR = orig_export_dir

    def test_query_token_rejected_on_get_and_post_but_allowed_on_ws(self):
        for path in (
            f"/api/meta?deck_token={self.token}",
            f"/api/meta?token={self.token}",
            f"/ring/sample.pcap?deck_token={self.token}",
            f"/api/exportfile?dir=20260101&table=wifi&deck_token={self.token}",
        ):
            code, _, _ = self._request("GET", path)
            self.assertEqual(code, 401, f"Expected 401 for query-token GET {path}, got {code}")

        for qparam in ("deck_token", "token"):
            code, _, _ = self._request(
                "POST",
                f"/api/action?{qparam}={self.token}",
                body={"action": "watch_add", "key": "query-tok-post"},
                headers={"Origin": f"http://127.0.0.1:{self.port}"},
            )
            self.assertEqual(code, 401, f"Expected 401 for query-token POST ?{qparam}=, got {code}")

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key FROM watch").fetchall()
        conn.close()
        self.assertEqual(rows, [])

        # WebSocket upgrades explicitly opt in to allow_query_token=True
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        for qparam in ("token", "deck_token"):
            raw = (
                f"GET /ws?{qparam}={self.token} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            resp = self._raw_http(raw)
            self.assertTrue(
                resp.startswith(b"HTTP/1.0 101") or resp.startswith(b"HTTP/1.1 101"),
                f"Expected 101 for WS ?{qparam}=, got {resp[:120]!r}",
            )

    def test_exportfile_works_via_header_and_cookie_without_query_token(self):
        export_dir = os.path.join(self.tmpdir, "exports")
        bundle_dir = os.path.join(export_dir, "20260101_000000")
        os.makedirs(bundle_dir, exist_ok=True)
        csv_bytes = b"bssid,ssid\nAA:BB:CC:DD:EE:FF,TESTNET\n"
        with open(os.path.join(bundle_dir, "wifi.csv"), "wb") as fh:
            fh.write(csv_bytes)

        orig_export_dir = deck_server.EXPORT_DIR
        orig_loopback = deck_server.H._client_is_loopback
        try:
            deck_server.EXPORT_DIR = export_dir
            deck_server.H._client_is_loopback = lambda self: False

            path = "/api/exportfile?dir=20260101_000000&table=wifi"
            for hdrs in (
                {"Authorization": f"Bearer {self.token}"},
                {"X-Deck-Token": self.token},
                {"Cookie": f"deck_token={self.token}"},
            ):
                code, body, _ = self._request("GET", path, headers=hdrs)
                self.assertEqual(code, 200, f"Expected 200 for {hdrs}, got {code}")
                self.assertEqual(body, csv_bytes)

            # Query token alone must be rejected
            code, _, _ = self._request("GET", f"{path}&deck_token={self.token}")
            self.assertEqual(code, 401)
        finally:
            deck_server.EXPORT_DIR = orig_export_dir
            deck_server.H._client_is_loopback = orig_loopback

    def test_cross_site_get_rejected_on_protected_api_and_ring_routes(self):
        protected_paths = (
            "/api/meta",
            "/api/stage2",
            "/ring/sample.pcap",
            "/api/exportfile?dir=20260101&table=wifi",
        )
        bad_header_sets = (
            {"Sec-Fetch-Site": "cross-site", "Authorization": f"Bearer {self.token}"},
            {"Origin": "https://evil.example", "Authorization": f"Bearer {self.token}"},
            {"Origin": "null", "Authorization": f"Bearer {self.token}"},
            {"Origin": f"http://127.0.0.1:{self.port + 1}", "Authorization": f"Bearer {self.token}"},
        )
        for path in protected_paths:
            for hdrs in bad_header_sets:
                code, _, _ = self._request("GET", path, headers=hdrs)
                self.assertEqual(code, 403, f"Expected 403 for cross-site GET {path} headers={hdrs}, got {code}")

        # Same-origin GET with valid token must still succeed
        same_origin_hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Sec-Fetch-Site": "same-origin",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        code, _, _ = self._request("GET", "/api/meta", headers=same_origin_hdrs)
        self.assertEqual(code, 200)
        code, body, _ = self._request("GET", "/ring/sample.pcap", headers=same_origin_hdrs)
        self.assertEqual(code, 200)
        self.assertEqual(body, b"PCAPDATA")

    def test_portless_host_rejected_on_nonstandard_port_and_allowed_on_80_443(self):
        for path in ("/api/meta", "/"):
            raw = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Connection: close\r\n\r\n"
            )
            resp = self._raw_http(raw)
            self.assertTrue(
                resp.startswith(b"HTTP/1.0 403") or resp.startswith(b"HTTP/1.1 403"),
                f"Expected 403 for portless Host on {path}, got {resp[:80]!r}",
            )

        # Verify standard ports 80 and 443 allow omitted port while non-standard 8400 rejects it
        class _DummyServer:
            def __init__(self, port):
                self.server_address = ("127.0.0.1", port)

        class _StubHandler(deck_server.H):
            def __init__(self, host_hdr, srv_port):
                self.headers = {"Host": host_hdr}
                self.server = _DummyServer(srv_port)
                self.sent = []

            def _send(self, code, body, ctype="application/json", extra_headers=None):
                self.sent.append((code, body))

        for std_port in (80, 443):
            h = _StubHandler("127.0.0.1", std_port)
            self.assertTrue(h._check_host(), f"Portless Host should be allowed on port {std_port}")
            self.assertEqual(h.sent, [])

        h_8400 = _StubHandler("127.0.0.1", 8400)
        self.assertFalse(h_8400._check_host())
        self.assertEqual(h_8400.sent[0][0], 403)

        h_8400_explicit = _StubHandler("127.0.0.1:8400", 8400)
        self.assertTrue(h_8400_explicit._check_host())
        self.assertEqual(h_8400_explicit.sent, [])

    def test_post_content_length_validation_and_size_cap(self):
        for bad_cl in ("invalid", "", "   ", "-1", "-100", "+5", "1.5", "1_000"):
            raw = (
                f"POST /api/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Length: {bad_cl}\r\n"
                f"Connection: close\r\n\r\n"
            )
            resp = self._raw_http(raw)
            self.assertTrue(
                resp.startswith(b"HTTP/1.0 400") or resp.startswith(b"HTTP/1.1 400"),
                f"Expected 400 for Content-Length={bad_cl!r}, got {resp[:120]!r}",
            )

        # Duplicate Content-Length headers must return 400
        raw_dup = (
            f"POST /api/action HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Length: 2\r\n"
            f"Content-Length: 2\r\n"
            f"Connection: close\r\n\r\n{{}}"
        )
        resp_dup = self._raw_http(raw_dup)
        self.assertTrue(
            resp_dup.startswith(b"HTTP/1.0 400") or resp_dup.startswith(b"HTTP/1.1 400"),
            f"Expected 400 for duplicate Content-Length, got {resp_dup[:120]!r}",
        )

        # Oversized Content-Length exceeding MAX_POST_BODY_BYTES must return 413
        oversized = deck_server.MAX_POST_BODY_BYTES + 1
        raw_big = (
            f"POST /api/action HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Length: {oversized}\r\n"
            f"Connection: close\r\n\r\n"
        )
        resp_big = self._raw_http(raw_big)
        self.assertTrue(
            resp_big.startswith(b"HTTP/1.0 413") or resp_big.startswith(b"HTTP/1.1 413"),
            f"Expected 413 for Content-Length={oversized}, got {resp_big[:120]!r}",
        )

        # Omitted Content-Length on empty POST defaults to 0 and does not error on Content-Length parsing
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/api/verify")
            conn.putheader("Host", f"127.0.0.1:{self.port}")
            conn.putheader("Origin", f"http://127.0.0.1:{self.port}")
            conn.putheader("Authorization", f"Bearer {self.token}")
            conn.endheaders()
            resp_empty = conn.getresponse()
            body_empty = resp_empty.read()
            self.assertEqual(resp_empty.status, 400)
            self.assertEqual(json.loads(body_empty).get("err"), "invalid_name")
        finally:
            conn.close()

    def test_index_html_export_links_omit_query_token_and_auth_sets_cookie(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("&deck_token=", html)
        self.assertIn('document.cookie="deck_token="+encodeURIComponent(v)+"; Path=/; SameSite=Strict"', html)
        self.assertIn('data-export-file="1"', html)


if __name__ == "__main__":
    unittest.main()
