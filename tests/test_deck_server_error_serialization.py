#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck API JSON error serialization and HTTP 500 handling."""

import http.client
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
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
        self._orig_sent = deck_server.SENT
        self._orig_acks_file = deck_server.ACKS_FILE
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_map_core = deck_server.MAP_CORE
        self._orig_ha_token_file = deck_server.HA_TOKEN_FILE
        self._orig_ha_url = deck_server.HA_URL
        self._orig_readf_base = deck_server.READF_BASE_DIR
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
        deck_server.SENT = self._orig_sent
        deck_server.ACKS_FILE = self._orig_acks_file
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.MAP_CORE = self._orig_map_core
        deck_server.HA_TOKEN_FILE = self._orig_ha_token_file
        deck_server.HA_URL = self._orig_ha_url
        deck_server.READF_BASE_DIR = self._orig_readf_base
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, extra_headers=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(
            self.base_url + path,
            headers=headers,
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def _get_raw(self, path, extra_headers=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        if extra_headers:
            headers.update(extra_headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(), dict(resp.getheaders())
        finally:
            conn.close()

    def _post_raw(self, path, raw_body, extra_headers=None):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.base_url,
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(
            self.base_url + path,
            data=raw_body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def _post_json(self, path, payload, extra_headers=None):
        return self._post_raw(path, json.dumps(payload).encode("utf-8"), extra_headers=extra_headers)

    def _assert_security_and_json_headers(self, headers):
        lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower.get("content-type"), "application/json")
        self.assertEqual(lower.get("cache-control"), "no-store")
        self.assertEqual(lower.get("referrer-policy"), "no-referrer")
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
        """GET /api/exports returns HTTP 500 and omits internal filesystem path."""
        with mock.patch("deck_server.os.listdir", side_effect=FileNotFoundError("[Errno 2] No such file or directory: '/data/adb/edge-core/export'")):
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

    def test_html_pages_emit_per_request_csp_nonce_and_referrer_policy(self):
        """GET / and GET /map/ emit CSP with unique per-request nonces and Referrer-Policy."""
        for path in ("/", "/map/"):
            with self.subTest(path=path):
                s1, b1, h1 = self._get(path)
                s2, b2, h2 = self._get(path)
                self.assertEqual(s1, 200)
                self.assertEqual(s2, 200)
                self.assertIn('meta name="deck-token"', b1)

                low1 = {k.lower(): v for k, v in h1.items()}
                low2 = {k.lower(): v for k, v in h2.items()}
                self.assertEqual(low1.get("referrer-policy"), "no-referrer")
                self.assertEqual(low2.get("referrer-policy"), "no-referrer")

                csp1 = low1.get("content-security-policy", "")
                csp2 = low2.get("content-security-policy", "")
                self.assertIn("default-src 'self'", csp1)
                self.assertIn("style-src 'self' 'unsafe-inline'", csp1)
                self.assertIn("connect-src 'self' ws: wss:", csp1)
                self.assertIn("img-src 'self' data: blob:", csp1)
                self.assertIn("media-src 'self'", csp1)
                self.assertIn("font-src 'self'", csp1)
                self.assertIn("object-src 'none'", csp1)
                self.assertIn("base-uri 'none'", csp1)
                self.assertIn("frame-ancestors 'self'", csp1)

                m1 = re.search(r"script-src\s+([^;]+)", csp1)
                m2 = re.search(r"script-src\s+([^;]+)", csp2)
                self.assertIsNotNone(m1)
                self.assertIsNotNone(m2)
                self.assertNotIn("'unsafe-inline'", m1.group(1))

                n1 = re.search(r"'nonce-([A-Za-z0-9_-]+)'", m1.group(1))
                n2 = re.search(r"'nonce-([A-Za-z0-9_-]+)'", m2.group(1))
                self.assertIsNotNone(n1)
                self.assertIsNotNone(n2)
                self.assertNotEqual(n1.group(1), n2.group(1))

                self.assertIn(f'<script nonce="{n1.group(1)}">', b1)
                self.assertIn(f'<script nonce="{n2.group(1)}">', b2)
                self.assertNotIn("<script>", b1)

    def test_send_file_range_emits_referrer_policy_on_200_and_304(self):
        status, _, h200 = self._get_raw("/assets/operator_hud.webp")
        self.assertEqual(status, 200)
        low200 = {k.lower(): v for k, v in h200.items()}
        self.assertEqual(low200.get("referrer-policy"), "no-referrer")
        etag = low200.get("etag")
        self.assertTrue(etag)

        status304, _, h304 = self._get_raw("/assets/operator_hud.webp", extra_headers={"If-None-Match": etag})
        self.assertEqual(status304, 304)
        low304 = {k.lower(): v for k, v in h304.items()}
        self.assertEqual(low304.get("referrer-policy"), "no-referrer")

    def test_post_malformed_json_returns_400_without_parser_internals(self):
        """Malformed JSON on POST endpoints returns HTTP 400 with generic message."""
        expected_errs = {
            "/api/action": "invalid JSON payload",
            "/api/ack": "invalid_json",
            "/api/verify": "invalid JSON payload",
            "/api/operator/select": "invalid JSON payload",
            "/api/operator/generate": "invalid JSON payload",
        }
        for path, expected_err in expected_errs.items():
            with self.subTest(path=path):
                status, body, headers = self._post_raw(path, b"{bad")
                self.assertEqual(status, 400)
                self._assert_security_and_json_headers(headers)
                parsed = json.loads(body)
                self.assertEqual(parsed, {"ok": False, "err": expected_err})
                self.assertNotIn("Expecting property name", body)

    def test_baseline_and_ack_missing_canary_dir_omit_internal_path(self):
        """Failing filesystem paths in POST /api/action (baseline) and POST /api/ack do not leak paths."""
        canary = "canary_secret_dir_9f8e7d"
        deck_server.SENT = os.path.join(self.tmpdir, canary, "edge-core")
        blocker = os.path.join(self.tmpdir, canary)
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("not a dir")
        deck_server.ACKS_FILE = os.path.join(blocker, "acks.json")

        with self.assertLogs("deck_server", level="ERROR") as cm:
            status, body, headers = self._post_json("/api/action", {"action": "baseline"})
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn(canary, body)
        self.assertTrue(any("baseline" in msg for msg in cm.output))

        with self.assertLogs("deck_server", level="ERROR") as cm:
            status, body, headers = self._post_json("/api/ack", {"id": "alert-1", "state": "ACK"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "ack_write_failed"})
        self.assertNotIn(canary, body)
        self.assertTrue(any("/api/ack" in msg for msg in cm.output))

    def test_do_action_and_readf_sanitize_exceptions(self):
        """do_action handlers and _read_allowed_state_file log tracebacks and return generic errors."""
        canary = "canary_action_leak_4a3b2c"

        with mock.patch("deck_server.subprocess.run", side_effect=OSError(f"cannot exec /{canary}/lte_decode.py")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "internal server error"})
        self.assertNotIn(canary, json.dumps(res))

        with mock.patch("deck_server.os.makedirs", side_effect=PermissionError(f"denied /{canary}/export")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "internal server error"})
        self.assertNotIn(canary, json.dumps(res))

        with mock.patch("builtins.open", side_effect=FileNotFoundError(f"missing /{canary}/service.sh")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "internal server error"})
        self.assertNotIn(canary, json.dumps(res))

        with mock.patch("urllib.request.urlopen", side_effect=OSError(f"conn refused /{canary}/pull")):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertNotIn(canary, json.dumps(res))
        self.assertTrue(all(item[1] == "upstream error" for item in res["pulled"]))

        deck_server.READF_BASE_DIR = os.path.join(self.tmpdir, canary)
        with self.assertLogs("deck_server", level="ERROR"):
            res = deck_server._read_allowed_state_file("edge-core/lte_state.json")
        self.assertEqual(res, {"ok": False, "err": "file read failed"})
        self.assertNotIn(canary, json.dumps(res))

    def test_operator_select_preserves_validation_and_sanitizes_io_errors(self):
        status, body, _ = self._post_json("/api/operator/select", {"name": "", "source": "local"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"ok": False, "err": "invalid name"})

        status, body, _ = self._post_json("/api/operator/select", {"source": "untrusted"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"ok": False, "err": "invalid source"})

        canary = "canary_op_select_path"
        with mock.patch("deck_server._write_op_active", side_effect=OSError(f"disk full /{canary}/active.json")):
            with self.assertLogs("deck_server", level="ERROR"):
                status, body, _ = self._post_json(
                    "/api/operator/select",
                    {"name": "RECON02", "source": "local"},
                )
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"ok": False, "err": "internal server error"})
        self.assertNotIn(canary, body)

    def test_ha_proxy_and_apartment_map_js_sanitize_upstream_errors(self):
        canary = "canary_upstream_secret_host"
        ha_tok = os.path.join(self.tmpdir, "ha_token")
        with open(ha_tok, "w", encoding="utf-8") as fh:
            fh.write("dummy-ha-token\n")
        deck_server.HA_TOKEN_FILE = ha_tok
        deck_server.MAP_CORE = os.path.join(self.tmpdir, "nonexistent_amap.js")

        with mock.patch("urllib.request.urlopen", side_effect=OSError(f"dial failed {canary}:8123")):
            with self.assertLogs("deck_server", level="ERROR"):
                status, raw_body, headers = self._get_raw("/ham/api/states")
        body = raw_body.decode("utf-8")
        self.assertEqual(status, 502)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "upstream error"})
        self.assertNotIn(canary, body)

        with mock.patch("urllib.request.urlopen", side_effect=OSError(f"dial failed {canary}:8123")):
            with self.assertLogs("deck_server", level="ERROR"):
                status, raw_body, headers = self._get_raw("/map/apartment-map.js")
        body = raw_body.decode("utf-8")
        self.assertEqual(status, 502)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "upstream error"})
        self.assertNotIn(canary, body)

    def test_geojson_and_csv_export_sanitize_errors(self):
        canary = "canary_export_db_path"
        deck_server.RFDB = os.path.join(self.tmpdir, canary, "rf.db")

        with self.assertLogs("deck_server", level="ERROR"):
            gj = deck_server.geojson_export()
        parsed = json.loads(gj)
        self.assertEqual(parsed["meta"], {"err": "export unavailable"})
        self.assertNotIn(canary, gj)

        with self.assertLogs("deck_server", level="ERROR"):
            csv_out = deck_server.csv_export("wifi")
        self.assertEqual(csv_out, "# export unavailable")
        self.assertNotIn(canary, csv_out)


if __name__ == "__main__":
    unittest.main()
