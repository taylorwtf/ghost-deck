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
            "usb_pull_state.json": '{"status": "auth_unconfigured", "pulled": 0}',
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

    def test_readf_rejects_usb_pull_token_directly_and_via_symlink(self):
        token_secret = "deadbeef" * 8
        token_path = os.path.join(self.edge_core_dir, "usb_pull_token")
        with open(token_path, "w", encoding="utf-8") as fh:
            fh.write(token_secret + "\n")
        os.chmod(token_path, 0o600)

        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        for key in (
            "edge-core/usb_pull_token",
            "/data/adb/edge-core/usb_pull_token",
            "edge-core/usb-pull-auth/usb_pull_token",
            "/data/adb/edge-core/usb-pull-auth/usb_pull_token",
        ):
            code, body, _ = self._request(
                "POST",
                "/api/action",
                body={"action": "readf", "file": key},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), {"ok": False, "err": "not whitelisted"})
            self.assertNotIn(token_secret, body.decode("utf-8"))

        # Even if usb_pull_state.json is replaced with a symlink to usb_pull_token, O_NOFOLLOW rejects it
        state_link = os.path.join(self.edge_core_dir, "usb_pull_state.json")
        os.symlink(token_path, state_link)
        code, body, _ = self._request(
            "POST",
            "/api/action",
            body={"action": "readf", "file": "edge-core/usb_pull_state.json"},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"ok": False, "err": "not whitelisted"})
        self.assertNotIn(token_secret, body.decode("utf-8"))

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

    def test_index_html_export_links_omit_query_token_and_signin_sets_cookie(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('/api/exportfile?dir=\'+encodeURIComponent(e.dir)+\'&table=\'+encodeURIComponent(t)+\'">', html)
        self.assertNotIn("&deck_token=", html)
        self.assertIn('document.cookie="deck_token="+encodeURIComponent(v)+"; Path=/; SameSite=Strict";', html)

    def test_index_html_auth_prompt_verifies_token_against_api_version(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn(
            '_origFetch.call(window,"/api/version",{method:"GET",cache:"no-store",credentials:"same-origin",headers:{"Authorization":"Bearer "+v}})',
            html,
        )
        self.assertNotIn(
            '_origFetch.call(window,"/api/meta",',
            html,
        )

    def test_api_version_auth_succeeds_and_rejects_when_rfdb_missing_or_empty(self):
        missing_db = os.path.join(self.tmpdir, "missing_rf.db")
        empty_db = os.path.join(self.tmpdir, "empty_rf.db")
        sqlite3.connect(empty_db).close()

        orig_rfdb = deck_server.RFDB
        try:
            for label, db_path in (("missing", missing_db), ("empty", empty_db)):
                with self.subTest(rfdb=label):
                    deck_server.RFDB = db_path
                    code, body, _ = self._request(
                        "GET",
                        "/api/version",
                        headers={"Authorization": f"Bearer {self.token}"},
                    )
                    self.assertEqual(code, 200)
                    parsed = json.loads(body)
                    self.assertIn("version", parsed)

                    code_bad, _, hdrs_bad = self._request(
                        "GET",
                        "/api/version",
                        headers={"Authorization": "Bearer wrong-token"},
                    )
                    self.assertEqual(code_bad, 401)
                    self.assertIn("ghost-deck", hdrs_bad.get("WWW-Authenticate", ""))

                    code_unauth, _, _ = self._request("GET", "/api/version")
                    self.assertEqual(code_unauth, 401)
        finally:
            deck_server.RFDB = orig_rfdb

    @staticmethod
    def _recv_ws_frame(sock, timeout=3.0):
        sock.settimeout(timeout)

        def _recv_exact(n):
            buf = b""
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    raise EOFError("socket closed mid-frame")
                buf += chunk
            return buf

        hdr = _recv_exact(2)
        length = hdr[1] & 0x7F
        if length == 126:
            length = int.from_bytes(_recv_exact(2), "big")
        elif length == 127:
            length = int.from_bytes(_recv_exact(8), "big")
        return _recv_exact(length)

    def _open_ws(self, path, user_agent=None, origin=None):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: 127.0.0.1:{self.port}",
            f"Origin: {origin if origin is not None else f'http://127.0.0.1:{self.port}'}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        if user_agent is not None:
            lines.append(f"User-Agent: {user_agent}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(3.0)
        sock.sendall(raw)
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
        header_part, leftover = resp.split(b"\r\n\r\n", 1) if b"\r\n\r\n" in resp else (resp, b"")
        return sock, header_part, leftover

    @staticmethod
    def _encode_ws_client_frame(payload, opcode=0x01, masked=True, mask_key=b"\x37\xfa\x21\x3d"):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        b0 = 0x80 | (opcode & 0x0F)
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

    def test_kiosk_ws_upgrade_and_heartbeat_update_last_kiosk_ts(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        orig_hidden = deck_server.KIOSK_HIDDEN[0]
        orig_poll = deck_server.WS_POLL_INTERVAL
        orig_hb = deck_server.WS_HEARTBEAT_INTERVAL
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 0.12
        try:
            # Unauthenticated /ws with kiosk User-Agent must not update LAST_KIOSK_TS
            deck_server.LAST_KIOSK_TS[0] = 0.0
            deck_server.KIOSK_HIDDEN[0] = False
            sock, hdr, _ = self._open_ws("/ws", user_agent="Mozilla/5.0 (Linux; Android 10; wv)")
            sock.close()
            self.assertTrue(hdr.startswith(b"HTTP/1.0 401") or hdr.startswith(b"HTTP/1.1 401"), hdr[:80])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Authenticated /ws with non-kiosk User-Agent must not update LAST_KIOSK_TS or KIOSK_HIDDEN
            sock, hdr, _ = self._open_ws(
                f"/ws?token={self.token}",
                user_agent="Mozilla/5.0 (X11; Linux x86_64)",
            )
            try:
                self.assertTrue(hdr.startswith(b"HTTP/1.0 101") or hdr.startswith(b"HTTP/1.1 101"), hdr[:80])
                sock.sendall(self._encode_ws_client_frame(json.dumps({"hb_ack": True, "hidden": True})))
                time.sleep(0.2)
                self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)
                self.assertFalse(deck_server.KIOSK_HIDDEN[0])
            finally:
                sock.close()

            # Authenticated /ws with kiosk User-Agent updates LAST_KIOSK_TS on handshake and client hb_ack (not unacked server hb)
            deck_server.LAST_KIOSK_TS[0] = 0.0
            deck_server.KIOSK_HIDDEN[0] = False
            before_ws = time.time()
            with mock.patch.object(deck_server, "get_s2_snapshot", return_value=(b'{"snap":1}', "hash-1")):
                sock, hdr, leftover = self._open_ws(
                    f"/ws?token={self.token}",
                    user_agent="Mozilla/5.0 (Linux; Android 10; wv)",
                )
                try:
                    self.assertTrue(hdr.startswith(b"HTTP/1.0 101") or hdr.startswith(b"HTTP/1.1 101"), hdr[:80])
                    if not leftover:
                        first_payload = self._recv_ws_frame(sock)
                        self.assertEqual(first_payload, b'{"snap":1}')
                    ts_after_handshake = deck_server.LAST_KIOSK_TS[0]
                    self.assertGreaterEqual(ts_after_handshake, before_ws)

                    # Receive a server heartbeat frame WITHOUT acknowledging: LAST_KIOSK_TS must NOT advance
                    hb_payload = self._recv_ws_frame(sock, timeout=3.0)
                    hb_data = json.loads(hb_payload.decode("utf-8"))
                    self.assertTrue(hb_data.get("hb"))
                    time.sleep(0.1)
                    self.assertEqual(deck_server.LAST_KIOSK_TS[0], ts_after_handshake)

                    # Send a masked client heartbeat ack: LAST_KIOSK_TS MUST advance and KIOSK_HIDDEN updates
                    time.sleep(0.02)
                    sock.sendall(self._encode_ws_client_frame(json.dumps({"hb_ack": True, "hidden": False})))
                    deadline = time.time() + 1.0
                    while deck_server.LAST_KIOSK_TS[0] <= ts_after_handshake and time.time() < deadline:
                        time.sleep(0.01)
                    self.assertGreater(deck_server.LAST_KIOSK_TS[0], ts_after_handshake)
                    self.assertFalse(deck_server.KIOSK_HIDDEN[0])

                    # Send a masked visibility frame reporting hidden=True
                    ts_before_hidden = deck_server.LAST_KIOSK_TS[0]
                    time.sleep(0.02)
                    sock.sendall(self._encode_ws_client_frame(json.dumps({"vis": True, "hidden": True})))
                    deadline = time.time() + 1.0
                    while not deck_server.KIOSK_HIDDEN[0] and time.time() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(deck_server.KIOSK_HIDDEN[0])
                    self.assertGreater(deck_server.LAST_KIOSK_TS[0], ts_before_hidden)
                finally:
                    sock.close()
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts
            deck_server.KIOSK_HIDDEN[0] = orig_hidden
            deck_server.WS_POLL_INTERVAL = orig_poll
            deck_server.WS_HEARTBEAT_INTERVAL = orig_hb

    def test_kiosk_post_updates_last_kiosk_ts_only_when_authenticated(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        origin = f"http://127.0.0.1:{self.port}"
        try:
            # Unauthenticated kiosk POST must not update LAST_KIOSK_TS
            deck_server.LAST_KIOSK_TS[0] = 0.0
            code, _, _ = self._request(
                "POST",
                "/api/ack",
                body={"id": "alert-1", "state": "ACK"},
                headers={"Origin": origin, "User-Agent": "deckkiosk/1.0"},
            )
            self.assertEqual(code, 401)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Bad Origin kiosk POST with valid token must not update LAST_KIOSK_TS
            code, _, _ = self._request(
                "POST",
                "/api/ack",
                body={"id": "alert-1", "state": "ACK"},
                headers={
                    "Origin": "http://evil.example",
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "deckkiosk/1.0",
                },
            )
            self.assertEqual(code, 403)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Authenticated non-kiosk POST must not update LAST_KIOSK_TS
            code, _, _ = self._request(
                "POST",
                "/api/ack",
                body={"id": "alert-1", "state": "ACK"},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Authenticated kiosk POST (/api/ack with wv) updates LAST_KIOSK_TS
            before_ack = time.time()
            code, _, _ = self._request(
                "POST",
                "/api/ack",
                body={"id": "alert-2", "state": "ACK"},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "Mozilla/5.0 (Linux; Android 10; wv)",
                },
            )
            self.assertEqual(code, 200)
            self.assertGreaterEqual(deck_server.LAST_KIOSK_TS[0], before_ack)

            # Authenticated kiosk POST (/api/action with deckkiosk) updates LAST_KIOSK_TS
            deck_server.LAST_KIOSK_TS[0] = 0.0
            before_act = time.time()
            code, _, _ = self._request(
                "POST",
                "/api/action",
                body={"action": "watch_add", "key": "kiosk-post-liveness"},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "deckkiosk/1.0",
                },
            )
            self.assertEqual(code, 200)
            self.assertGreaterEqual(deck_server.LAST_KIOSK_TS[0], before_act)
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_parse_display_awake_and_is_display_awake_edge_cases(self):
        self.assertTrue(deck_server.parse_display_awake("  mWakefulness=Awake\n  Display Power: state=ON\n"))
        self.assertFalse(deck_server.parse_display_awake("  mWakefulness=Asleep\n  Display Power: state=OFF\n"))
        self.assertFalse(deck_server.parse_display_awake("  mWakefulness=Dozing\n"))
        self.assertFalse(deck_server.parse_display_awake("  Display Power: state=DOZE_SUSPEND\n"))
        self.assertFalse(deck_server.parse_display_awake("  mWakefulness=Awake\n  Display Power: state=OFF\n"))
        self.assertTrue(deck_server.parse_display_awake("  mInteractive=true\n"))
        self.assertFalse(deck_server.parse_display_awake("  mInteractive=false\n"))
        self.assertIsNone(deck_server.parse_display_awake(""))
        self.assertIsNone(deck_server.parse_display_awake("unrelated output"))

        with mock.patch.object(deck_server.subprocess, "run", side_effect=FileNotFoundError("no dumpsys")):
            self.assertIsNone(deck_server.is_display_awake())

        with mock.patch.object(
            deck_server.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["/system/bin/dumpsys", "power"], timeout=10),
        ), mock.patch.object(deck_server, "evt") as mock_evt:
            self.assertIsNone(deck_server.is_display_awake(timeout=5))
            self.assertTrue(any("timeout" in str(call) for call in mock_evt.call_args_list))

    def test_kiosk_watch_skips_silence_restart_when_display_asleep_or_unavailable(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        now = 10000.0
        try:
            # Display asleep: silence > 300s must NOT trigger force-stop or screen wakeup
            deck_server.LAST_KIOSK_TS[0] = now - 360.0
            asleep_res = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "power"],
                returncode=0,
                stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
                stderr="",
            )
            with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None)
            self.assertEqual(len(mock_run.call_args_list), 1)
            self.assertEqual(mock_run.call_args_list[0].args[0], ["/system/bin/dumpsys", "power"])
            self.assertEqual(mock_run.call_args_list[0].kwargs.get("timeout"), deck_server.KIOSK_CMD_TIMEOUT)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)

            # Missing dumpsys binary (non-Android env): must safely skip silence restart
            with mock.patch.object(deck_server.subprocess, "run", side_effect=FileNotFoundError("no dumpsys")) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None)
            self.assertEqual(len(mock_run.call_args_list), 1)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_awake_silence_restart_uses_timeouts_and_logs_timeout(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        now = 20000.0
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd == ["/system/bin/dumpsys", "power"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
                    stderr="",
                )
            if cmd == ["/system/bin/wm", "dismiss-keyguard"]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 10))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        try:
            deck_server.LAST_KIOSK_TS[0] = now - 360.0
            with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(deck_server, "evt") as mock_evt:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None)

            cmds = [c[0] for c in calls]
            self.assertEqual(
                cmds,
                [
                    ["/system/bin/dumpsys", "power"],
                    ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                    ["/system/bin/input", "keyevent", "224"],
                    ["/system/bin/wm", "dismiss-keyguard"],
                    ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
                ],
            )
            for cmd, kwargs in calls:
                self.assertEqual(kwargs.get("timeout"), deck_server.KIOSK_CMD_TIMEOUT, f"missing timeout for {cmd}")
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now)
            self.assertTrue(
                any("cmd timeout" in str(call) and "dismiss-keyguard" in str(call) for call in mock_evt.call_args_list),
                mock_evt.call_args_list,
            )
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_hot_reload_does_not_wake_sleeping_display(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html>v2</html>")
        mtime = os.path.getmtime(idx_path)
        now = 30000.0
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd == ["/system/bin/dumpsys", "power"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        try:
            deck_server.LAST_KIOSK_TS[0] = now - 10.0
            with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(deck_server, "evt") as mock_evt:
                new_mtime = deck_server.kiosk_watch_step(
                    mtime - 5.0, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None
                )

            self.assertEqual(new_mtime, mtime)
            cmds = [c[0] for c in calls]
            self.assertEqual(
                cmds,
                [
                    ["/system/bin/dumpsys", "power"],
                    ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                    ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
                ],
            )
            self.assertNotIn(["/system/bin/input", "keyevent", "224"], cmds)
            self.assertNotIn(["/system/bin/wm", "dismiss-keyguard"], cmds)
            for cmd, kwargs in calls:
                self.assertEqual(kwargs.get("timeout"), deck_server.KIOSK_CMD_TIMEOUT, f"missing timeout for {cmd}")
            self.assertTrue(
                any("hot-reload" in str(call) for call in mock_evt.call_args_list),
                mock_evt.call_args_list,
            )
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_wake_grace_window_prevents_restart_when_traffic_resumes(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        now = 40000.0
        state = deck_server.new_kiosk_watch_state()
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            # Asleep tick after 360s silence leaves LAST_KIOSK_TS unchanged and skips restart
            deck_server.LAST_KIOSK_TS[0] = now - 360.0
            with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None, state=state)
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)
            self.assertFalse(state["last_awake"])
            self.assertIsNone(state["wake_grace_until"])

            # First awake tick starts wake grace window and does NOT force-stop
            t_wake = now + 20.0
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=t_wake, sleep_fn=lambda _: None, state=state)
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)
            self.assertTrue(state["last_awake"])
            self.assertEqual(state["wake_grace_until"], t_wake + deck_server.KIOSK_WAKE_GRACE_TIMEOUT)

            # Authenticated kiosk traffic arrives during the wake grace window
            t_traffic = t_wake + 15.0
            self.assertTrue(deck_server.touch_kiosk_liveness("Mozilla/5.0 (Linux; Android 11; wv)", now=t_traffic))
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], t_traffic)

            # Next awake tick clears the grace window without polling dumpsys power or restarting
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t_wake + 20.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [])
            self.assertIsNone(state["wake_grace_until"])

            # Later awake tick past the original grace deadline still skips dumpsys power and does not restart
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime,
                    env={},
                    idx_path=idx_path,
                    now=t_wake + deck_server.KIOSK_WAKE_GRACE_TIMEOUT + 20.0,
                    sleep_fn=lambda _: None,
                    state=state,
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [])
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_restarts_frozen_kiosk_after_wake_grace_expires(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        now = 50000.0
        state = deck_server.new_kiosk_watch_state()
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            deck_server.LAST_KIOSK_TS[0] = now - 360.0
            with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res):
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None, state=state)

            # Wake at t_wake -> grace window active, no restart
            t_wake = now + 20.0
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=t_wake, sleep_fn=lambda _: None, state=state)
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])

            # Still inside grace window (40s after wake) -> still no restart
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t_wake + 40.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])

            # Grace window expired with no traffic -> force-stop and relaunch MainActivity
            t_expire = t_wake + deck_server.KIOSK_WAKE_GRACE_TIMEOUT
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == ["/system/bin/dumpsys", "power"]:
                    return awake_res
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run):
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t_expire, sleep_fn=lambda _: None, state=state
                )

            cmds = [c[0] for c in calls]
            self.assertEqual(
                cmds,
                [
                    ["/system/bin/dumpsys", "power"],
                    ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                    ["/system/bin/input", "keyevent", "224"],
                    ["/system/bin/wm", "dismiss-keyguard"],
                    ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
                ],
            )
            for cmd, kwargs in calls:
                self.assertEqual(kwargs.get("timeout"), deck_server.KIOSK_CMD_TIMEOUT, f"missing timeout for {cmd}")
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], t_expire)
            self.assertIsNone(state["wake_grace_until"])
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_near_threshold_sleep_receives_wake_grace_window(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        t0 = 60000.0
        state = deck_server.new_kiosk_watch_state()
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            deck_server.LAST_KIOSK_TS[0] = t0

            # Asleep at 270s (under 300s silence threshold)
            with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t0 + 270.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertFalse(state["last_awake"])

            # Wakes at 290s (still under 300s silence threshold) -> starts 60s grace until t0 + 350s
            t_wake = t0 + 290.0
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t_wake, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertEqual(state["wake_grace_until"], t_wake + deck_server.KIOSK_WAKE_GRACE_TIMEOUT)

            # At 310s (past 300s silence threshold, only 20s after wake) -> grace window prevents restart
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t0 + 310.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], t0)

            # At 350s (grace expired, no traffic) -> restarts
            t_expire = t_wake + deck_server.KIOSK_WAKE_GRACE_TIMEOUT
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if cmd == ["/system/bin/dumpsys", "power"]:
                    return awake_res
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run):
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=t_expire, sleep_fn=lambda _: None, state=state
                )
            self.assertIn(["/system/bin/am", "force-stop", "com.local.deckkiosk"], calls)
            self.assertIn(["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"], calls)
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_unknown_display_state_never_restarts_or_corrupts_state(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        now = 70000.0
        state = deck_server.new_kiosk_watch_state()
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            deck_server.LAST_KIOSK_TS[0] = now - 360.0

            # Unknown display state on initial tick -> no restart, timestamp unchanged
            with mock.patch.object(deck_server, "is_display_awake", return_value=None), \
                 mock.patch.object(deck_server.subprocess, "run") as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None, state=state)
            self.assertEqual(mock_run.call_count, 0)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)
            self.assertIsNone(state["last_awake"])

            # Asleep -> unknown -> awake still detects the sleep-to-wake transition and grants grace
            with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res):
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=now + 20.0, sleep_fn=lambda _: None, state=state
                )
            self.assertFalse(state["last_awake"])

            with mock.patch.object(deck_server, "is_display_awake", return_value=None), \
                 mock.patch.object(deck_server.subprocess, "run") as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=now + 40.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual(mock_run.call_count, 0)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 360.0)
            self.assertFalse(state["last_awake"])

            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=now + 60.0, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
            self.assertEqual(state["wake_grace_until"], now + 60.0 + deck_server.KIOSK_WAKE_GRACE_TIMEOUT)
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts

    def test_kiosk_watch_active_and_startup_ticks_skip_dumpsys_power(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        orig_mono = deck_server.LAST_KIOSK_MONO[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        state = deck_server.new_kiosk_watch_state()
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            # At startup (LAST_KIOSK_MONO == 0.0), watch step must not fork dumpsys power
            deck_server.LAST_KIOSK_TS[0] = 0.0
            deck_server.LAST_KIOSK_MONO[0] = 0.0
            with mock.patch.object(deck_server.time, "monotonic", return_value=1000.0), \
                 mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state)
            self.assertEqual(mock_run.call_count, 0)

            # Active kiosk traffic followed by ticks below near_silence threshold (240s) -> zero forks
            with mock.patch.object(deck_server.time, "monotonic", return_value=1000.0):
                self.assertTrue(deck_server.touch_kiosk_liveness("Mozilla/5.0 (Linux; Android 11; wv)"))
            self.assertEqual(deck_server.LAST_KIOSK_MONO[0], 1000.0)

            for dt in (20.0, 120.0, 239.0):
                with mock.patch.object(deck_server.time, "monotonic", return_value=1000.0 + dt), \
                     mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                    deck_server.kiosk_watch_step(
                        mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state
                    )
                self.assertEqual(mock_run.call_count, 0, f"unexpected dumpsys fork at dt={dt}")

            # At near_silence threshold (300 - 60 = 240s), display check activates
            with mock.patch.object(deck_server.time, "monotonic", return_value=1240.0), \
                 mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts
            deck_server.LAST_KIOSK_MONO[0] = orig_mono

    def test_is_display_awake_sysfs_fast_path_and_dumpsys_fallback(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        orig_mono = deck_server.LAST_KIOSK_MONO[0]
        bl_path = os.path.join(self.tmpdir, "brightness")
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        try:
            # Sysfs brightness == 0 -> False without calling dumpsys power
            with open(bl_path, "w", encoding="utf-8") as fh:
                fh.write("0\n")
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", bl_path), \
                 mock.patch.object(deck_server.subprocess, "run") as mock_run:
                self.assertFalse(deck_server.is_display_awake())
            self.assertEqual(mock_run.call_count, 0)

            # Asleep kiosk_watch_step tick with sysfs brightness == 0 forks zero subprocesses
            state = deck_server.new_kiosk_watch_state()
            deck_server.LAST_KIOSK_MONO[0] = 1000.0
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", bl_path), \
                 mock.patch.object(deck_server.time, "monotonic", return_value=1360.0), \
                 mock.patch.object(deck_server.subprocess, "run") as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual(mock_run.call_count, 0)
            self.assertTrue(state["asleep"])
            self.assertFalse(state["last_awake"])

            # Sysfs brightness > 0 -> True without calling dumpsys power
            with open(bl_path, "w", encoding="utf-8") as fh:
                fh.write("128\n")
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", bl_path), \
                 mock.patch.object(deck_server.subprocess, "run") as mock_run:
                self.assertTrue(deck_server.is_display_awake())
            self.assertEqual(mock_run.call_count, 0)

            # Non-integer sysfs content -> falls back to dumpsys power
            with open(bl_path, "w", encoding="utf-8") as fh:
                fh.write("not-a-number\n")
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", bl_path), \
                 mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res) as mock_run:
                self.assertFalse(deck_server.is_display_awake())
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])

            # Missing sysfs path -> falls back to dumpsys power
            missing_path = os.path.join(self.tmpdir, "does-not-exist")
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", missing_path), \
                 mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                self.assertTrue(deck_server.is_display_awake())
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])

            # Unreadable sysfs path (directory) -> falls back to dumpsys power
            with mock.patch.object(deck_server, "BACKLIGHT_BRIGHTNESS_PATH", self.tmpdir), \
                 mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                self.assertTrue(deck_server.is_display_awake())
            self.assertEqual([c.args[0] for c in mock_run.call_args_list], [["/system/bin/dumpsys", "power"]])
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts
            deck_server.LAST_KIOSK_MONO[0] = orig_mono

    def test_kiosk_watch_monotonic_clock_ignores_wall_clock_sntp_steps(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        orig_mono = deck_server.LAST_KIOSK_MONO[0]
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        asleep_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Asleep\n  Display Power: state=OFF\n",
            stderr="",
        )
        awake_res = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
            stderr="",
        )
        try:
            # 1. Forward +400s wall-clock step must NOT trigger a false silence restart
            state_fwd = deck_server.new_kiosk_watch_state()
            wall_clock = [1700000000.0]
            mono_clock = [2000.0]

            with mock.patch.object(deck_server.time, "time", side_effect=lambda: wall_clock[0]), \
                 mock.patch.object(deck_server.time, "monotonic", side_effect=lambda: mono_clock[0]):
                self.assertTrue(deck_server.touch_kiosk_liveness("Mozilla/5.0 (Linux; Android 11; wv)"))
                # SNTP steps wall clock forward by +400s while only 20s of monotonic time pass
                wall_clock[0] += 400.0
                mono_clock[0] += 20.0
                with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                    deck_server.kiosk_watch_step(
                        mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state_fwd
                    )
            self.assertEqual(mock_run.call_count, 0)

            # 2. Backward -3600s wall-clock step must NOT stall wake-grace expiry / recovery
            state_bwd = deck_server.new_kiosk_watch_state()
            wall_clock[0] = 1700000000.0
            mono_clock[0] = 5000.0

            with mock.patch.object(deck_server.time, "time", side_effect=lambda: wall_clock[0]), \
                 mock.patch.object(deck_server.time, "monotonic", side_effect=lambda: mono_clock[0]):
                self.assertTrue(deck_server.touch_kiosk_liveness("Mozilla/5.0 (Linux; Android 11; wv)"))

                # Display sleeps after 360s of monotonic silence
                wall_clock[0] += 360.0
                mono_clock[0] += 360.0
                with mock.patch.object(deck_server.subprocess, "run", return_value=asleep_res):
                    deck_server.kiosk_watch_step(
                        mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state_bwd
                    )
                self.assertTrue(state_bwd["asleep"])

                # Display wakes 20s later -> enters 60s monotonic wake grace
                wall_clock[0] += 20.0
                mono_clock[0] += 20.0
                t_wake_mono = mono_clock[0]
                with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res):
                    deck_server.kiosk_watch_step(
                        mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state_bwd
                    )
                self.assertEqual(state_bwd["wake_grace_until"], t_wake_mono + deck_server.KIOSK_WAKE_GRACE_TIMEOUT)

                # SNTP steps wall clock backward by -3600s while 60s of monotonic time pass
                wall_clock[0] -= 3600.0
                mono_clock[0] += deck_server.KIOSK_WAKE_GRACE_TIMEOUT
                calls = []

                def fake_run(cmd, **kwargs):
                    calls.append(cmd)
                    if cmd == ["/system/bin/dumpsys", "power"]:
                        return awake_res
                    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

                with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run):
                    deck_server.kiosk_watch_step(
                        mtime, env={}, idx_path=idx_path, now=None, sleep_fn=lambda _: None, state=state_bwd
                    )

            self.assertIn(["/system/bin/am", "force-stop", "com.local.deckkiosk"], calls)
            self.assertIn(["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"], calls)
            self.assertIsNone(state_bwd["wake_grace_until"])
            self.assertEqual(deck_server.LAST_KIOSK_MONO[0], mono_clock[0])
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts
            deck_server.LAST_KIOSK_MONO[0] = orig_mono

    def test_fleet_per_node_token_scoped_to_ingest_and_bound_node_id(self):
        scout_tok = "fleet-scout-scoped-token-0123456789abcdef"
        env = {"DECK_FLEET_TOKENS": json.dumps({"scout": scout_tok})}
        with mock.patch.dict(os.environ, env, clear=False):
            headers = {"Authorization": f"Bearer {scout_tok}"}
            # Succeeds on POST /api/fleet/ingest for matching node_id
            status, body, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout", "role": "mobile"},
                headers=headers,
            )
            self.assertEqual(status, 200, body)
            self.assertTrue(json.loads(body)["ok"])

            # Rejects mismatched node_id with HTTP 403
            status, body, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "other-sensor", "role": "mobile"},
                headers=headers,
            )
            self.assertEqual(status, 403, body)
            self.assertIn(b"forbidden_node_id", body)

            # Fails with HTTP 401 on admin and read routes
            for method, path, payload in (
                ("POST", "/api/action", {"action": "watch_add", "key": "x"}),
                ("GET", "/ham/api/states", None),
                ("POST", "/ham/api/services/light/turn_on", {"entity_id": "light.x"}),
                ("POST", "/api/operator/select", {"name": "ROGUE"}),
                ("GET", "/api/fleet", None),
                ("GET", "/api/stage2", None),
            ):
                status, _, _ = self._request(method, path, body=payload, headers=headers)
                self.assertEqual(status, 401, f"expected 401 for fleet token on {method} {path}")

    def test_fleet_tokens_0600_file_and_rejects_permissive_mode(self):
        tok_file = os.path.join(self.tmpdir, "fleet_tokens.json")
        scout_tok = "fleet-file-token-abcdef0123456789"
        with open(tok_file, "w", encoding="utf-8") as fh:
            json.dump({"scout2": scout_tok}, fh)
        os.chmod(tok_file, 0o600)

        headers = {"Authorization": f"Bearer {scout_tok}"}
        with mock.patch.dict(os.environ, {"DECK_FLEET_TOKENS": tok_file}, clear=False):
            status, body, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout2"},
                headers=headers,
            )
            self.assertEqual(status, 200, body)

            status, _, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout3"},
                headers=headers,
            )
            self.assertEqual(status, 403)

            # Overly permissive mode must fail closed
            os.chmod(tok_file, 0o644)
            status, _, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout2"},
                headers=headers,
            )
            self.assertEqual(status, 401)

    def test_shared_fleet_ingest_token_scoped_to_ingest_only(self):
        shared_tok = "shared-fleet-ingest-token-9876543210"
        with mock.patch.dict(os.environ, {"DECK_FLEET_INGEST_TOKEN": shared_tok}, clear=False):
            headers = {"Authorization": f"Bearer {shared_tok}"}
            status, body, _ = self._request(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout-shared"},
                headers=headers,
            )
            self.assertEqual(status, 200, body)
            self.assertTrue(json.loads(body)["ok"])

            for method, path, payload in (
                ("POST", "/api/action", {"action": "watch_add", "key": "x"}),
                ("GET", "/ham/api/states", None),
                ("POST", "/api/operator/select", {"name": "ROGUE"}),
                ("GET", "/api/fleet", None),
            ):
                status, _, _ = self._request(method, path, body=payload, headers=headers)
                self.assertEqual(status, 401, f"expected 401 for shared fleet token on {method} {path}")

    def test_ws_client_frame_parser_bounds_and_coalesced_frames(self):
        # Coalesced masked text frame + close frame must yield the text frame AND signal close
        buf = bytearray()
        buf.extend(self._encode_ws_client_frame(json.dumps({"vis": True, "hidden": True})))
        buf.extend(self._encode_ws_client_frame(b"", opcode=0x08))
        frames, should_close = deck_server._parse_ws_client_frames(buf, max_payload=256)
        self.assertTrue(should_close)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0], 0x01)
        self.assertEqual(json.loads(frames[0][1].decode("utf-8")), {"vis": True, "hidden": True})

        # Oversized frame header (length > max_payload) must close immediately without waiting for payload
        oversize_hdr = bytearray(b"\x81\xfe" + (5000).to_bytes(2, "big") + b"\x01\x02\x03\x04")
        frames, should_close = deck_server._parse_ws_client_frames(oversize_hdr, max_payload=4096)
        self.assertEqual(frames, [])
        self.assertTrue(should_close)
        self.assertEqual(len(oversize_hdr), 0)

        # Unmasked client text frame must be rejected per RFC 6455
        unmasked = bytearray(self._encode_ws_client_frame(b'{"hb_ack":true}', masked=False))
        frames, should_close = deck_server._parse_ws_client_frames(unmasked, max_payload=256)
        self.assertEqual(frames, [])
        self.assertTrue(should_close)

        # Fragmented single frame across two chunks parses cleanly once complete
        full = self._encode_ws_client_frame(json.dumps({"hb_ack": True, "hidden": False}))
        part_buf = bytearray(full[:5])
        frames, should_close = deck_server._parse_ws_client_frames(part_buf, max_payload=256)
        self.assertEqual(frames, [])
        self.assertFalse(should_close)
        part_buf.extend(full[5:])
        frames, should_close = deck_server._parse_ws_client_frames(part_buf, max_payload=256)
        self.assertFalse(should_close)
        self.assertEqual(len(frames), 1)
        self.assertEqual(json.loads(frames[0][1].decode("utf-8")), {"hb_ack": True, "hidden": False})

    def test_kiosk_hidden_state_pauses_and_resumes_silence_restarts_and_post_heartbeat(self):
        orig_ts = deck_server.LAST_KIOSK_TS[0]
        orig_hidden = deck_server.KIOSK_HIDDEN[0]
        origin = f"http://127.0.0.1:{self.port}"
        idx_path = os.path.join(self.tmpdir, "index.html")
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        mtime = os.path.getmtime(idx_path)
        try:
            deck_server.LAST_KIOSK_TS[0] = 0.0
            deck_server.KIOSK_HIDDEN[0] = False

            # Unauthenticated POST /api/kiosk/heartbeat is rejected with 401
            code, _, _ = self._request(
                "POST",
                "/api/kiosk/heartbeat",
                body={"vis": True, "hidden": True},
                headers={"Origin": origin, "User-Agent": "deckkiosk/1.0"},
            )
            self.assertEqual(code, 401)
            self.assertFalse(deck_server.KIOSK_HIDDEN[0])

            # Authenticated non-kiosk POST /api/kiosk/heartbeat does not mutate kiosk state
            code, body, _ = self._request(
                "POST",
                "/api/kiosk/heartbeat",
                body={"vis": True, "hidden": True},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(deck_server.KIOSK_HIDDEN[0])
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Authenticated kiosk POST /api/kiosk/heartbeat sets hidden=True and refreshes LAST_KIOSK_TS
            before_post = time.time()
            code, body, _ = self._request(
                "POST",
                "/api/kiosk/heartbeat",
                body={"vis": True, "hidden": True},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "Mozilla/5.0 (Linux; Android 10; wv)",
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)["hidden"])
            self.assertTrue(deck_server.KIOSK_HIDDEN[0])
            self.assertGreaterEqual(deck_server.LAST_KIOSK_TS[0], before_post)

            # While hidden=True, silence > 300s must NOT trigger silence restart even if display reports awake
            now = 50000.0
            deck_server.LAST_KIOSK_TS[0] = now - 400.0
            awake_res = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "power"],
                returncode=0,
                stdout="  mWakefulness=Awake\n  Display Power: state=ON\n",
                stderr="",
            )
            state = deck_server.new_kiosk_watch_state()
            with mock.patch.object(deck_server.subprocess, "run", return_value=awake_res) as mock_run:
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None, state=state
                )
            self.assertEqual(mock_run.call_count, 0)
            self.assertEqual(deck_server.LAST_KIOSK_TS[0], now - 400.0)

            # Kiosk reports hidden=False via POST heartbeat -> resumes liveness checks
            code, body, _ = self._request(
                "POST",
                "/api/kiosk/heartbeat",
                body={"vis": True, "hidden": False},
                headers={
                    "Origin": origin,
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "deckkiosk/1.0",
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(json.loads(body)["hidden"])
            self.assertFalse(deck_server.KIOSK_HIDDEN[0])

            # After 300s of silence while visible, watchdog triggers bounded-timeout silence restart
            deck_server.LAST_KIOSK_TS[0] = now - 360.0
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == ["/system/bin/dumpsys", "power"]:
                    return awake_res
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run):
                deck_server.kiosk_watch_step(
                    mtime, env={}, idx_path=idx_path, now=now, sleep_fn=lambda _: None, state=state
                )
            cmds = [c[0] for c in calls]
            self.assertEqual(
                cmds,
                [
                    ["/system/bin/dumpsys", "power"],
                    ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                    ["/system/bin/input", "keyevent", "224"],
                    ["/system/bin/wm", "dismiss-keyguard"],
                    ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
                ],
            )
            for cmd, kwargs in calls:
                self.assertEqual(kwargs.get("timeout"), deck_server.KIOSK_CMD_TIMEOUT, f"missing timeout for {cmd}")
        finally:
            deck_server.LAST_KIOSK_TS[0] = orig_ts
            deck_server.KIOSK_HIDDEN[0] = orig_hidden

    def test_index_html_ws_heartbeat_and_visibility_es5(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("_sendKioskState(true)", html)
        self.assertIn("_sendKioskState(false)", html)
        self.assertIn("/api/kiosk/heartbeat", html)
        self.assertIn("if(ws&&ws.readyState===1)", html)

        import re
        import shutil
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL)
            for idx, script in enumerate(scripts):
                if not script.strip():
                    continue
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, f"Inline script #{idx} failed acorn --ecma5:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
