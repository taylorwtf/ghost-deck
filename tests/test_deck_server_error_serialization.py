#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck API JSON error serialization and HTTP 500 handling."""

import hashlib
import http.client
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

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
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz TEXT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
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


class TestDeckServerErrorSerialization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_err_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "test-error-serialization-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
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
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers={"Authorization": f"Bearer {self.token}"})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8"), dict(resp.getheaders())
        finally:
            conn.close()

    def _post(self, path, raw_body, content_type="application/json"):
        data = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Origin": self.base_url,
                "Content-Type": content_type,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def _assert_security_and_json_headers(self, headers):
        lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower.get("content-type"), "application/json")
        self.assertEqual(lower.get("cache-control"), "no-store")
        self.assertEqual(lower.get("x-content-type-options"), "nosniff")
        self.assertEqual(lower.get("x-frame-options"), "SAMEORIGIN")

    def test_field_non_numeric_mhz_injection_returns_500_valid_json(self):
        """Exact verification check from the task spec."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:ff", "TestAP", 1, "2412", -50, "WPA2", "Vendor", 1000.0, 2000.0),
        )
        conn.execute(
            "UPDATE wifi SET mhz = ? WHERE bssid = ?",
            ('2412", "injected": true, "x": "', "aa:bb:cc:dd:ee:ff"),
        )
        conn.commit()
        conn.close()

        with self.assertLogs("deck_server", level="ERROR") as cm:
            status, body, headers = self._get("/api/field")

        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        parsed = json.loads(body)
        self.assertEqual(parsed, {"error": "internal server error"})
        self.assertNotIn("injected", parsed)
        self.assertNotIn("2412", body)
        self.assertTrue(any("/api/field" in msg for msg in cm.output))

    def test_exports_missing_dir_returns_500_without_path_disclosure(self):
        """GET /api/exports returns HTTP 500 on PermissionError and omits internal filesystem path."""
        with mock.patch("deck_server.os.listdir", side_effect=PermissionError("[Errno 13] Permission denied: '/data/adb/edge-core/export'")):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._get("/api/exports")

        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        parsed = json.loads(body)
        self.assertEqual(parsed, {"error": "internal server error"})
        self.assertNotIn("/data/adb/edge-core/export", body)
        self.assertTrue(any("/api/exports" in msg for msg in cm.output))

    def test_all_five_endpoints_serialize_special_char_exceptions_safely(self):
        """All five GET routes return HTTP 500, valid JSON, no leaked paths/quotes/backslashes/newlines."""
        malicious_exc = RuntimeError(
            'boom "quote" \\backslash\\\nline2 ", "injected": true, "p": "/data/adb/edge-core/export/rf.db'
        )
        cases = [
            ("/api/stage2", "deck_server.s2_bundle"),
            ("/api/exports", "deck_server.os.listdir"),
            ("/api/field", "deck_server.field_bundle"),
            ("/api/insights", "deck_server.insights_bundle"),
            ("/api/hist", "deck_server.hist_bundle"),
        ]
        for path, target in cases:
            with self.subTest(path=path):
                with mock.patch(target, side_effect=malicious_exc):
                    with self.assertLogs("deck_server", level="ERROR") as cm:
                        status, body, headers = self._get(path)

                self.assertEqual(status, 500)
                self._assert_security_and_json_headers(headers)
                parsed = json.loads(body)
                self.assertEqual(parsed, {"error": "internal server error"})
                self.assertNotIn("injected", parsed)
                self.assertNotIn("/data/adb/edge-core", body)
                self.assertNotIn("backslash", body)
                self.assertTrue(any(path in msg for msg in cm.output))

    def test_contact_api_missing_key_returns_400_valid_json(self):
        status, body, headers = self._get("/api/contact")
        self.assertEqual(status, 400)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"err": "key"})

    def test_success_responses_preserve_schemas(self):
        """Healthy HTTP 200 responses on affected endpoints remain intact."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("11:22:33:44:55:66", "GoodAP", 6, "2437", -55, "WPA2", "Vendor", 1000.0, 2000.0),
        )
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/field")
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertIn("keys", parsed)
        self.assertIn("evts", parsed)
        self.assertIn("watch", parsed)

        status, body, _ = self._get("/api/insights")
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertIn("contacts", parsed)

        status, body, _ = self._get("/api/hist")
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertIsInstance(parsed, dict)

        status, body, _ = self._get("/api/stage2")
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertIn("wifi", parsed)
        self.assertIn("ring", parsed)

    def test_post_endpoints_sanitize_unexpected_exceptions_and_log(self):
        """POST /api/operator/select, /api/operator/generate, /api/verify, and /api/action sanitize exceptions."""
        secret_exc = RuntimeError('leak "/data/adb/secret/key" \\backslash\\\n"injected":true')

        # 1. /api/operator/select unexpected error -> 500 sanitized
        assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(assets_dir, exist_ok=True)
        with open(os.path.join(assets_dir, "operator_hud.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        with mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
             mock.patch.object(deck_server, "_write_op_active", side_effect=secret_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post(
                    "/api/operator/select",
                    json.dumps({
                        "name": "RECON01",
                        "portrait": "/assets/operator_hud.png",
                        "video": "",
                        "source": "local",
                    }),
                )
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn("/data/adb/secret", body)
        self.assertTrue(any("/api/operator/select" in m for m in cm.output))

        # 2. /api/operator/generate unexpected error -> 500 sanitized
        with mock.patch.object(deck_server.H, "_op_generate", side_effect=secret_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/operator/generate", json.dumps({"prompt": "cyber"}))
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn("/data/adb/secret", body)
        self.assertTrue(any("/api/operator/generate" in m for m in cm.output))

        # 3. /api/verify unexpected error -> 500 sanitized
        with mock.patch.object(deck_server, "vault_verify", side_effect=secret_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/verify", json.dumps({"name": "a.dlf", "sha": "0" * 64}))
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn("/data/adb/secret", body)
        self.assertTrue(any("/api/verify" in m for m in cm.output))

        # 4. /api/action unexpected error -> 500 sanitized
        with mock.patch.object(deck_server, "do_action", side_effect=secret_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/action", json.dumps({"action": "baseline"}))
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn("/data/adb/secret", body)
        self.assertTrue(any("/api/action" in m for m in cm.output))

        # 5. Malformed JSON on POST endpoints -> 400 without leaking raw parser detail
        for path in ("/api/operator/select", "/api/operator/generate", "/api/verify", "/api/action"):
            with self.subTest(malformed_json=path):
                status, body, headers = self._post(path, "{bad json")
                self.assertEqual(status, 400)
                self._assert_security_and_json_headers(headers)
                parsed = json.loads(body)
                self.assertFalse(parsed["ok"])
                self.assertNotIn("Expecting property name", body)

    def test_ha_proxy_and_map_asset_sanitize_502_errors(self):
        """ha_proxy logs upstream errors with fixed 502; /map/apartment-map.js returns sanitized 404/500."""
        secret_exc = OSError("dial tcp 192.168.137.1:8123 /secret/internal: connection refused")

        token_file = os.path.join(self.tmpdir, "ha_token")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("ha-test-token\n")

        with mock.patch.object(deck_server, "HA_TOKEN_FILE", token_file), \
             mock.patch.object(deck_server.urllib.request, "urlopen", side_effect=secret_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._get("/ham/api/states")
        self.assertEqual(status, 502)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "upstream request failed"})
        self.assertNotIn("192.168.137.1", body)
        self.assertNotIn("/secret/internal", body)
        self.assertTrue(any("/ham/api/states" in m for m in cm.output))

        missing_core = os.path.join(self.tmpdir, "missing_amap.js")
        with mock.patch.object(deck_server, "MAP_CORE", missing_core):
            status, body, _ = self._get("/map/apartment-map.js")
        self.assertEqual(status, 404)
        self.assertEqual(body, "apartment-map.js not found")
        self.assertNotIn(self.tmpdir, body)

        unreadable_core = os.path.join(self.tmpdir, "amap_dir_secret")
        os.makedirs(unreadable_core, exist_ok=True)
        with mock.patch.object(deck_server, "MAP_CORE", unreadable_core):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, _ = self._get("/map/apartment-map.js")
        self.assertEqual(status, 500)
        self.assertEqual(body, "failed to read apartment-map.js")
        self.assertNotIn("amap_dir_secret", body)
        self.assertNotIn(self.tmpdir, body)
        self.assertTrue(any("Failed to read MAP_CORE" in m for m in cm.output))

    def test_read_allowed_state_file_and_do_action_branches_sanitize_errors(self):
        """_read_allowed_state_file and do_action branches log exceptions and return fixed error strings."""
        secret_path = "/data/adb/secret/internal_file"

        # _read_allowed_state_file
        base_dir = os.path.join(self.tmpdir, "adb")
        os.makedirs(os.path.join(base_dir, "edge-core"), exist_ok=True)
        with mock.patch.object(deck_server.os, "open", side_effect=PermissionError(f"denied: {secret_path}")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server._read_allowed_state_file("edge-core/lte_state.json", base_dir=base_dir)
        self.assertEqual(res, {"ok": False, "err": "state file unavailable"})
        self.assertNotIn(secret_path, json.dumps(res))

        # baseline
        with mock.patch.object(deck_server, "SENT", os.path.join(self.tmpdir, "no_such_sent_dir")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "baseline"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "baseline reset failed"})
        self.assertNotIn("no_such_sent_dir", json.dumps(res))

        # decode
        with mock.patch.object(deck_server.subprocess, "run", side_effect=OSError(f"exec fail {secret_path}")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "decode failed"})
        self.assertNotIn(secret_path, json.dumps(res))

        # export outer error
        with mock.patch.object(deck_server.os, "makedirs", side_effect=PermissionError(f"denied {secret_path}")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "export failed"})
        self.assertNotIn(secret_path, json.dumps(res))

        # persist_decode
        with mock.patch("builtins.open", side_effect=PermissionError(f"denied {secret_path}")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "persist decode failed"})
        self.assertNotIn(secret_path, json.dumps(res))


class TestPrivilegedActionHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_harden_test_")
        self.token = "test-harden-token-0123456789abcdef"
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_sent = deck_server.SENT
        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_selfpull_dir = deck_server.SELFPULL_TARGET_DIR
        self._orig_selfpull_url = deck_server.SELFPULL_BASE_URL
        self._orig_selfpull_max = deck_server.SELFPULL_MAX_BYTES
        self._orig_selfpull_manifest = deck_server.SELFPULL_MANIFEST_FILE
        self._orig_op_max = deck_server.OP_IMAGE_MAX_BYTES

        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(deck_server.SENT, exist_ok=True)
        deck_server.DECK_DIR = self.tmpdir
        os.makedirs(os.path.join(self.tmpdir, "assets"), exist_ok=True)

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.SENT = self._orig_sent
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.SELFPULL_TARGET_DIR = self._orig_selfpull_dir
        deck_server.SELFPULL_BASE_URL = self._orig_selfpull_url
        deck_server.SELFPULL_MAX_BYTES = self._orig_selfpull_max
        deck_server.SELFPULL_MANIFEST_FILE = self._orig_selfpull_manifest
        deck_server.OP_IMAGE_MAX_BYTES = self._orig_op_max
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_guard_toggle_rejects_invalid_pids_and_clears_pid_file(self):
        pidf = os.path.join(deck_server.SENT, "guard-daemon.pid")
        for bad_pid in ("0", "-1", "1", "abc", "-9 123", "123;id", "+42"):
            with self.subTest(bad_pid=bad_pid):
                with open(pidf, "w", encoding="utf-8") as fh:
                    fh.write(bad_pid)
                with mock.patch.object(deck_server.os, "kill") as m_kill, \
                     mock.patch.object(deck_server.subprocess, "run") as m_run:
                    with self.assertLogs("deck_server", level="WARNING"):
                        res = deck_server.do_action(
                            {"action": "guard_toggle", "value": "off"},
                            auth_token=self.token,
                        )
                self.assertEqual(res, {"ok": False, "err": "invalid guard pid"})
                m_kill.assert_not_called()
                m_run.assert_not_called()
                with open(pidf, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "")

    def test_guard_toggle_handles_stale_and_valid_pids_safely(self):
        pidf = os.path.join(deck_server.SENT, "guard-daemon.pid")
        statef = os.path.join(deck_server.SENT, "guard.state")

        # Stale PID -> ProcessLookupError clears pid file and returns error
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("42424\n")
        with mock.patch.object(deck_server.os, "kill", side_effect=ProcessLookupError("no such process")) as m_kill:
            with self.assertLogs("deck_server", level="WARNING"):
                res = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "guard process not running"})
        m_kill.assert_called_once_with(42424, signal.SIGTERM)
        with open(pidf, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")

        # Valid running PID -> os.kill(SIGTERM), clears pid file, writes guard.state
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("51515\n")
        with mock.patch.object(deck_server.os, "kill") as m_kill:
            res = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        m_kill.assert_called_once_with(51515, signal.SIGTERM)
        with open(pidf, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")
        with open(statef, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "off 0 now")

    def _make_handler_instance(self):
        return deck_server.H.__new__(deck_server.H)

    def _mock_xai_url_response(self, image_url):
        payload = json.dumps({"data": [{"url": image_url}]}).encode("utf-8")
        cm = mock.MagicMock()
        cm.__enter__.return_value = io.BytesIO(payload)
        cm.__exit__.return_value = False
        return cm

    def test_op_generate_rejects_disallowed_schemes_hosts_and_private_ips(self):
        handler = self._make_handler_instance()

        disallowed_urls = [
            "http://imgen.x.ai/portrait.png",
            "file:///etc/passwd",
            "ftp://imgen.x.ai/portrait.png",
            "https://evil.example/portrait.png",
            "https://user:pass@imgen.x.ai/portrait.png",
            "https://imgen.x.ai:8443/portrait.png",
        ]
        for bad_url in disallowed_urls:
            with self.subTest(url=bad_url):
                with mock.patch.object(
                    deck_server.urllib.request, "urlopen", return_value=self._mock_xai_url_response(bad_url)
                ), mock.patch.object(deck_server.urllib.request, "build_opener") as m_opener:
                    with self.assertLogs("deck_server", level="WARNING"):
                        res = handler._op_generate({"prompt": "test", "api_key": "k", "save_key": False})
                self.assertEqual(res, {"ok": False, "err": "disallowed image url"})
                m_opener.assert_not_called()

        # Non-public resolved IPs on allowlisted host
        for bad_ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.10", "::1", "fe80::1"):
            with self.subTest(ip=bad_ip):
                fake_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
                with mock.patch.object(
                    deck_server.urllib.request,
                    "urlopen",
                    return_value=self._mock_xai_url_response("https://imgen.x.ai/portrait.png"),
                ), mock.patch.object(deck_server.socket, "getaddrinfo", return_value=fake_infos), \
                   mock.patch.object(deck_server.urllib.request, "build_opener") as m_opener:
                    with self.assertLogs("deck_server", level="WARNING"):
                        res = handler._op_generate({"prompt": "test", "api_key": "k", "save_key": False})
                self.assertEqual(res, {"ok": False, "err": "disallowed image url"})
                m_opener.assert_not_called()

    def test_op_generate_rejects_redirects_and_oversized_images_and_allows_valid(self):
        handler = self._make_handler_instance()
        public_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        # Direct test of _NoRedirectHandler
        redir = deck_server._NoRedirectHandler()
        with self.assertRaises(deck_server._DisallowedImageURLError):
            redir.redirect_request(
                urllib.request.Request("https://imgen.x.ai/a.png"),
                None,
                302,
                "Found",
                {},
                "http://127.0.0.1:8400/secret",
            )

        # Oversized remote image rejected without writing to assets/
        deck_server.OP_IMAGE_MAX_BYTES = 16
        big_cm = mock.MagicMock()
        big_cm.__enter__.return_value = io.BytesIO(b"X" * 32)
        big_cm.__exit__.return_value = False
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = big_cm

        with mock.patch.object(
            deck_server.urllib.request,
            "urlopen",
            return_value=self._mock_xai_url_response("https://imgen.x.ai/big.png"),
        ), mock.patch.object(deck_server.socket, "getaddrinfo", return_value=public_infos), \
           mock.patch.object(deck_server.urllib.request, "build_opener", return_value=fake_opener):
            with self.assertLogs("deck_server", level="WARNING"):
                res = handler._op_generate({"prompt": "test", "api_key": "k", "save_key": False})
        self.assertEqual(res, {"ok": False, "err": "image too large"})
        self.assertEqual(os.listdir(os.path.join(self.tmpdir, "assets")), [])

        # Valid HTTPS image within byte budget succeeds
        ok_bytes = b"\x89PNG\r\n\x1a\n1234"
        ok_cm = mock.MagicMock()
        ok_cm.__enter__.return_value = io.BytesIO(ok_bytes)
        ok_cm.__exit__.return_value = False
        fake_opener.open.return_value = ok_cm

        with mock.patch.object(
            deck_server.urllib.request,
            "urlopen",
            return_value=self._mock_xai_url_response("https://imgen.x.ai/ok.png"),
        ), mock.patch.object(deck_server.socket, "getaddrinfo", return_value=public_infos), \
           mock.patch.object(deck_server.urllib.request, "build_opener", return_value=fake_opener):
            res = handler._op_generate({"prompt": "test", "api_key": "k", "save_key": False})
        self.assertTrue(res["ok"])
        saved_fn = os.path.basename(res["active"]["portrait"])
        with open(os.path.join(self.tmpdir, "assets", saved_fn), "rb") as fh:
            self.assertEqual(fh.read(), ok_bytes)

    def test_selfpull_requires_opt_in_and_verified_manifest_and_writes_atomically(self):
        target_dir = os.path.join(self.tmpdir, "deck_target")
        os.makedirs(target_dir, exist_ok=True)
        deck_server.SELFPULL_TARGET_DIR = target_dir

        # 1. Disabled by default (opt-in flag missing)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ALLOW_SELFPULL", None)
            with mock.patch.object(deck_server.urllib.request, "urlopen") as m_open:
                res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "selfpull disabled"})
        m_open.assert_not_called()

        # 2. Enabled without manifest -> fails closed before any download
        deck_server.SELFPULL_MANIFEST_FILE = ""
        with mock.patch.dict(os.environ, {"DECK_ALLOW_SELFPULL": "1"}, clear=False):
            os.environ.pop("DECK_SELFPULL_MANIFEST", None)
            with mock.patch.object(deck_server.urllib.request, "urlopen") as m_open:
                with self.assertLogs("deck_server", level="ERROR"):
                    res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "selfpull manifest verification failed"})
        m_open.assert_not_called()

        # Start local HTTP server serving selfpull payloads
        served_files = {
            name: f"# verified content for {name}\n".encode("utf-8")
            for name in deck_server.SELFPULL_ALLOWED_FILES
        }

        class _SelfpullHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fname = self.path.lstrip("/")
                data = served_files.get(fname)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _SelfpullHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            deck_server.SELFPULL_BASE_URL = f"http://127.0.0.1:{srv.server_port}"
            manifest_path = os.path.join(self.tmpdir, "selfpull.sha256")
            manifest_lines = [
                f"{hashlib.sha256(served_files[n]).hexdigest()}  {n}"
                for n in deck_server.SELFPULL_ALLOWED_FILES
            ]
            manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")
            with open(manifest_path, "wb") as fh:
                fh.write(manifest_bytes)
            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

            # 3. Wrong manifest SHA-256 fails before downloading
            with mock.patch.dict(
                os.environ,
                {
                    "DECK_ALLOW_SELFPULL": "1",
                    "DECK_SELFPULL_MANIFEST": manifest_path,
                    "DECK_SELFPULL_MANIFEST_SHA256": "0" * 64,
                },
                clear=False,
            ):
                with self.assertLogs("deck_server", level="ERROR"):
                    res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertEqual(res, {"ok": False, "err": "selfpull manifest verification failed"})
            self.assertEqual(os.listdir(target_dir), [])

            # 4. Hash mismatch on one file must NOT overwrite existing file
            existing_server = os.path.join(target_dir, "deck_server.py")
            with open(existing_server, "wb") as fh:
                fh.write(b"ORIGINAL-SAFE-CONTENT")
            orig_payload = served_files["deck_server.py"]
            served_files["deck_server.py"] = b"TAMPERED-CONTENT"
            with mock.patch.dict(
                os.environ,
                {
                    "DECK_ALLOW_SELFPULL": "1",
                    "DECK_SELFPULL_MANIFEST": manifest_path,
                    "DECK_SELFPULL_MANIFEST_SHA256": manifest_sha,
                },
                clear=False,
            ):
                with self.assertLogs("deck_server", level="WARNING"):
                    res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertFalse(res["ok"])
            self.assertEqual(res["err"], "selfpull failed")
            pulled_map = dict(res["pulled"])
            self.assertEqual(pulled_map["deck_server.py"], "hash_mismatch")
            with open(existing_server, "rb") as fh:
                self.assertEqual(fh.read(), b"ORIGINAL-SAFE-CONTENT")
            served_files["deck_server.py"] = orig_payload

            # 5. Oversized download rejected without overwriting
            deck_server.SELFPULL_MAX_BYTES = 8
            with mock.patch.dict(
                os.environ,
                {
                    "DECK_ALLOW_SELFPULL": "1",
                    "DECK_SELFPULL_MANIFEST": manifest_path,
                    "DECK_SELFPULL_MANIFEST_SHA256": manifest_sha,
                },
                clear=False,
            ):
                with self.assertLogs("deck_server", level="WARNING"):
                    res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertFalse(res["ok"])
            pulled_map = dict(res["pulled"])
            self.assertEqual(pulled_map["deck_server.py"], "download_too_large")
            with open(existing_server, "rb") as fh:
                self.assertEqual(fh.read(), b"ORIGINAL-SAFE-CONTENT")

            # 6. Valid opt-in, manifest, sizes, and hashes succeed atomically via os.replace
            deck_server.SELFPULL_MAX_BYTES = 1024 * 1024
            replace_calls = []
            real_replace = os.replace

            def spy_replace(src, dst):
                replace_calls.append((src, dst))
                return real_replace(src, dst)

            with mock.patch.dict(
                os.environ,
                {
                    "DECK_ALLOW_SELFPULL": "1",
                    "DECK_SELFPULL_MANIFEST": manifest_path,
                    "DECK_SELFPULL_MANIFEST_SHA256": manifest_sha,
                },
                clear=False,
            ), mock.patch.object(deck_server.os, "replace", side_effect=spy_replace):
                res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertTrue(res["ok"])
            self.assertEqual(len(replace_calls), len(deck_server.SELFPULL_ALLOWED_FILES))
            for name in deck_server.SELFPULL_ALLOWED_FILES:
                with open(os.path.join(target_dir, name), "rb") as fh:
                    self.assertEqual(fh.read(), served_files[name])
            leftovers = [f for f in os.listdir(target_dir) if ".tmp." in f]
            self.assertEqual(leftovers, [])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
