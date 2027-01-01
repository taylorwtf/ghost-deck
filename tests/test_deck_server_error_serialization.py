#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck API JSON error serialization and HTTP 500 handling."""

import hashlib
import io
import json
import os
import shutil
import socket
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

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def _assert_security_and_json_headers(self, headers, cache_control="no-store"):
        lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower.get("content-type"), "application/json")
        self.assertEqual(lower.get("cache-control"), cache_control)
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

    def test_field_prov_exception_returns_500_valid_json(self):
        """GET /api/field_prov returns HTTP 500 JSON on unhandled exceptions without leaking internals."""
        malicious_exc = RuntimeError(
            'boom "quote" \\backslash\\\nline2 ", "injected": true, "p": "/data/adb/edge-core/gnss.jsonl"'
        )
        with mock.patch("deck_server.field_prov", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._get("/api/field_prov")

        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        parsed = json.loads(body)
        self.assertEqual(parsed, {"error": "internal server error"})
        self.assertNotIn("injected", parsed)
        self.assertNotIn("/data/adb/edge-core", body)
        self.assertTrue(any("/api/field_prov" in msg for msg in cm.output))

    def test_field_missing_rfdb_returns_200_empty_bundle(self):
        """GET /api/field degrades cleanly to an empty bundle when rf.db is absent."""
        orig_rfdb = deck_server.RFDB
        try:
            deck_server.RFDB = os.path.join(self.tmpdir, "absent_rf.db")
            status, body, headers = self._get("/api/field")
        finally:
            deck_server.RFDB = orig_rfdb

        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        parsed = json.loads(body)
        self.assertEqual(parsed["keys"], [])
        self.assertEqual(parsed["evts"], [])
        self.assertEqual(parsed["watch"], [])
        self.assertEqual(parsed["mins"], 1440)

    def test_sqlite_get_handlers_return_500_json_when_rfdb_missing_or_empty(self):
        """GET /api/meta, /api/contact, and /api/hists return HTTP 500 JSON instead of RemoteDisconnected."""
        missing_db = os.path.join(self.tmpdir, "absent_rf.db")
        empty_db = os.path.join(self.tmpdir, "empty_rf.db")
        sqlite3.connect(empty_db).close()

        endpoints = [
            ("/api/meta", "/api/meta"),
            ("/api/contact?key=w:aa:bb:cc:dd:ee:ff", "/api/contact"),
            ("/api/hists", "/api/hists"),
        ]
        orig_rfdb = deck_server.RFDB
        try:
            for label, db_path in (("missing", missing_db), ("empty", empty_db)):
                deck_server.RFDB = db_path
                for req_path, log_path in endpoints:
                    with self.subTest(rfdb=label, path=req_path):
                        with self.assertLogs("deck_server", level="ERROR") as cm:
                            status, body, headers = self._get(req_path)

                        self.assertEqual(status, 500)
                        self._assert_security_and_json_headers(headers)
                        self.assertEqual(json.loads(body), {"error": "internal server error"})
                        self.assertNotIn(self.tmpdir, body)
                        self.assertTrue(any(log_path in msg for msg in cm.output))
        finally:
            deck_server.RFDB = orig_rfdb

    def test_sqlite_get_handlers_preserve_healthy_200_responses(self):
        """Healthy HTTP 200 responses for /api/meta, /api/contact, and /api/hists remain intact."""
        status, body, headers = self._get("/api/meta")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        meta = json.loads(body)
        self.assertIn("watch", meta)
        self.assertIn("occ", meta)
        self.assertIn("presence_1h", meta)
        self.assertIn("hist_rows", meta)

        status, body, headers = self._get("/api/contact?key=w:11:22:33:44:55:66")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        contact = json.loads(body)
        self.assertEqual(contact["key"], "w:11:22:33:44:55:66")
        self.assertIn("hist", contact)

        status, body, headers = self._get("/api/hists")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        hists = json.loads(body)
        self.assertIsInstance(hists, dict)


    def _post(self, path, payload, raw=False):
        data = payload if raw else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Origin": self.base_url,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def test_post_handlers_sanitize_internal_exceptions_and_preserve_400_validation(self):
        secret = "SECRET_INTERNAL_PATH_/data/adb/secret.key_boom"
        malicious_exc = RuntimeError(secret)

        # /api/operator/select: validation errors return 400 with fixed string; unexpected errors return 500
        status, body, headers = self._post("/api/operator/select", {"portrait": "https://evil.example/x.png"})
        self.assertEqual(status, 400)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "invalid operator selection"})

        with mock.patch.object(deck_server.H, "_op_active", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/operator/select", {"name": "OP"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "operator selection failed"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("/api/operator/select" in msg for msg in cm.output))

        # /api/operator/generate: 500 sanitized
        with mock.patch.object(deck_server.H, "_op_generate", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/operator/generate", {"prompt": "recon"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "operator generation failed"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("/api/operator/generate" in msg for msg in cm.output))

        # /api/ack: 500 sanitized
        with mock.patch.object(deck_server, "acks_set", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/ack", {"id": "evt-1", "state": "ACK"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "ack_write_failed"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("/api/ack" in msg for msg in cm.output))

        # /api/verify: invalid JSON -> 400 fixed; unexpected error -> 500 sanitized
        status, body, _ = self._post("/api/verify", b"{bad-json", raw=True)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"ok": False, "err": "invalid_payload"})

        with mock.patch.object(deck_server, "vault_verify", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/verify", {"name": "seg.dlf", "sha": "abc"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "verify_failed"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("/api/verify" in msg for msg in cm.output))

        # /api/action: invalid JSON -> 400 fixed; unexpected error -> 500 sanitized
        status, body, _ = self._post("/api/action", b"{bad-json", raw=True)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"ok": False, "err": "invalid payload"})

        with mock.patch.object(deck_server, "do_action", side_effect=malicious_exc):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._post("/api/action", {"action": "baseline"})
        self.assertEqual(status, 500)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "action failed"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("/api/action" in msg for msg in cm.output))

    def test_ha_proxy_and_map_js_sanitize_exceptions(self):
        secret = "SECRET_HA_UPSTREAM_HOST_10.99.88.77"
        with mock.patch.object(deck_server, "_read_ha_token", return_value="ha-tok"), \
             mock.patch.object(deck_server._HA_PROXY_OPENER, "open", side_effect=RuntimeError(secret)):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, headers = self._get("/ham/api/states")
        self.assertEqual(status, 502)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "Home Assistant upstream error"})
        self.assertNotIn(secret, body)
        self.assertTrue(any("HA proxy request failed" in msg for msg in cm.output))

        with mock.patch.object(deck_server, "MAP_CORE", self.tmpdir):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body, _ = self._get("/map/apartment-map.js")
        self.assertEqual(status, 500)
        self.assertEqual(body, "failed to read apartment-map.js")
        self.assertNotIn(self.tmpdir, body)
        self.assertTrue(any("Failed to read MAP_CORE" in msg for msg in cm.output))

    def test_readf_exports_and_do_action_branches_sanitize_exceptions(self):
        secret = "SECRET_RAW_EXC_/data/adb/private/path"

        # _read_allowed_state_file
        edge_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(edge_dir, exist_ok=True)
        with mock.patch.object(deck_server.os, "open", side_effect=PermissionError(secret)):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                res = deck_server._read_allowed_state_file("edge-core/lte_state.json", base_dir=self.tmpdir)
        self.assertEqual(res, {"ok": False, "err": "failed to read state file"})
        self.assertNotIn(secret, json.dumps(res))
        self.assertTrue(any("Failed to read allowed state file" in msg for msg in cm.output))

        # iter_csv_export and iter_geojson_export
        with mock.patch.object(deck_server, "s2_db", side_effect=RuntimeError(secret)):
            with self.assertLogs("deck_server", level="ERROR"):
                csv_out = "".join(deck_server.iter_csv_export("wifi"))
            with self.assertLogs("deck_server", level="ERROR"):
                geo_out = "".join(deck_server.iter_geojson_export())
        self.assertEqual(csv_out, "# export unavailable")
        self.assertNotIn(secret, csv_out)
        self.assertEqual(json.loads(geo_out)["meta"]["err"], "export unavailable")
        self.assertNotIn(secret, geo_out)

        # do_action branches
        action_cases = [
            ({"action": "baseline"}, "builtins.open", OSError(secret), "baseline reset failed"),
            ({"action": "decode"}, "deck_server.subprocess.run", OSError(secret), "decode failed"),
            ({"action": "persist_decode"}, "builtins.open", OSError(secret), "persist_decode failed"),
            ({"action": "reload_kiosk"}, "deck_server.subprocess.Popen", OSError(secret), "reload_kiosk failed"),
            ({"action": "restart_chroot"}, "deck_server._write_op_file_atomic", OSError(secret), "restart_chroot failed"),
        ]
        for payload, patch_target, exc, expected_err in action_cases:
            with self.subTest(action=payload["action"]):
                with mock.patch(patch_target, side_effect=exc):
                    with self.assertLogs("deck_server", level="ERROR"):
                        res = deck_server.do_action(payload, auth_token=self.token)
                self.assertFalse(res["ok"])
                self.assertEqual(res["err"], expected_err)
                self.assertNotIn(secret, json.dumps(res))

        # export per-table error keeps table key without leaking raw exception text
        export_dir = os.path.join(self.tmpdir, "exports")
        os.makedirs(export_dir, exist_ok=True)
        with mock.patch.object(deck_server, "EXPORT_DIR", export_dir), \
             mock.patch.object(deck_server, "s2_db", side_effect=lambda: sqlite3.connect(self.db_path)):
            with self.assertLogs("deck_server", level="ERROR"):
                res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertIn("paging", res["errors"])
        self.assertEqual(res["errors"]["paging"], "table export failed")
        self.assertNotIn("no such table", res["errors"]["paging"])

    def test_guard_toggle_rejects_pid_0_1_negative_and_non_numeric_and_sanitizes_errors(self):
        for bad_pid in ("", "0", "1", "-1", "-42", "abc", "123; rm -rf /"):
            self.assertIsNone(deck_server._parse_guard_pid(bad_pid), f"Expected None for {bad_pid!r}")
        self.assertEqual(deck_server._parse_guard_pid("2"), 2)
        self.assertFalse(deck_server._is_guard_pid_alive(1))
        self.assertFalse(deck_server._is_guard_pid_alive(0))

        sent_dir = os.path.join(self.tmpdir, "guard_sent")
        os.makedirs(sent_dir, exist_ok=True)
        pid_file = os.path.join(sent_dir, "guard-daemon.pid")
        for bad_pid in ("0", "1", "-1", "not-a-pid"):
            with open(pid_file, "w", encoding="utf-8") as fh:
                fh.write(bad_pid)
            with mock.patch.object(deck_server, "SENT", sent_dir), \
                 mock.patch.object(deck_server.os, "kill") as mock_kill, \
                 mock.patch.object(
                     deck_server,
                     "_import_restore_paused_pmic_charging",
                     return_value=lambda **kw: {"ok": True},
                 ), \
                 mock.patch.object(
                     deck_server,
                     "_import_write_guard_state",
                     return_value=lambda *a, **kw: (True, None),
                 ):
                res = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
            self.assertTrue(res["ok"])
            mock_kill.assert_not_called()
            with open(pid_file, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "")

        # PermissionError on kill and OSError on Popen must not leak raw exception strings
        secret = "SECRET_PROC_DETAIL_EPERM"
        with open(pid_file, "w", encoding="utf-8") as fh:
            fh.write("4321")
        with mock.patch.object(deck_server, "SENT", sent_dir), \
             mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill", side_effect=PermissionError(secret)):
            with self.assertLogs("deck_server", level="ERROR"):
                res_perm = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertEqual(res_perm, {"ok": False, "err": "permission denied stopping guard"})
        self.assertNotIn(secret, json.dumps(res_perm))

        with mock.patch.object(deck_server, "SENT", sent_dir), \
             mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=False), \
             mock.patch.object(deck_server.subprocess, "Popen", side_effect=OSError(secret)):
            with self.assertLogs("deck_server", level="ERROR"):
                res_spawn = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertEqual(res_spawn, {"ok": False, "err": "failed to start guard daemon"})
        self.assertNotIn(secret, json.dumps(res_spawn))

    def test_op_generate_validates_image_url_ssrf_size_and_sanitizes_xai_error(self):
        # 1. Raw xAI request exception is sanitized
        secret = "SECRET_XAI_SOCKET_PATH_/tmp/sock"
        with mock.patch.object(deck_server._OP_GEN_OPENER, "open", side_effect=RuntimeError(secret)):
            with self.assertLogs("deck_server", level="ERROR"):
                status, body, _ = self._post(
                    "/api/operator/generate",
                    {"prompt": "recon", "api_key": "xai-test", "save_key": False},
                )
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertEqual(parsed, {"ok": False, "err": "xAI request failed"})
        self.assertNotIn(secret, body)

        # 2. Disallowed hosts and schemes are rejected before network fetch
        for bad_url in (
            "http://imgen.x.ai/a.png",
            "https://evil.example/a.png",
            "https://127.0.0.1/a.png",
            "https://[::1]/a.png",
            "https://user:pass@imgen.x.ai/a.png",
            "https://imgen.x.ai:8443/a.png",
        ):
            self.assertIsNone(deck_server._validate_op_image_url(bad_url), f"Should reject {bad_url!r}")

        # 3. Allowlisted host resolving to loopback/private/link-local/IPv4-mapped-loopback is rejected
        for bad_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254", "::1", "::ffff:127.0.0.1", "fe80::1"):
            addrinfo = [(socket.AF_INET6 if ":" in bad_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
            with mock.patch.object(deck_server.socket, "getaddrinfo", return_value=addrinfo):
                self.assertIsNone(
                    deck_server._validate_op_image_url("https://imgen.x.ai/op.png"),
                    f"Should reject resolved IP {bad_ip!r}",
                )

        # 4. DNS resolution failure is rejected
        with mock.patch.object(deck_server.socket, "getaddrinfo", side_effect=socket.gaierror("dns fail")):
            self.assertIsNone(deck_server._validate_op_image_url("https://imgen.x.ai/op.png"))

        # 5. Allowlisted host resolving to a public IP passes validation
        public_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(deck_server.socket, "getaddrinfo", return_value=public_addrinfo):
            self.assertEqual(
                deck_server._validate_op_image_url("https://imgen.x.ai/op.png"),
                "https://imgen.x.ai/op.png",
            )

    def test_selfpull_hardening_opt_in_manifest_hash_size_limit_and_atomic_write(self):
        deck_dir = os.path.join(self.tmpdir, "deck_selfpull")
        os.makedirs(deck_dir, exist_ok=True)
        for name in deck_server.SELFPULL_FILES:
            with open(os.path.join(deck_dir, name), "wb") as fh:
                fh.write(b"ORIGINAL_" + name.encode("utf-8"))

        # 1. Disabled by default
        with mock.patch.object(deck_server, "SELFPULL_ENABLED", False), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open") as mock_open:
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "selfpull disabled"})
        mock_open.assert_not_called()

        # 2. Missing manifest_sha256 when enabled
        with mock.patch.object(deck_server, "SELFPULL_ENABLED", True), \
             mock.patch.object(deck_server, "SELFPULL_MANIFEST_SHA256", ""), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open") as mock_open:
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "manifest sha256 required"})
        mock_open.assert_not_called()

        # Build valid payloads + manifest
        new_files = {name: (b"UPDATED_" + name.encode("utf-8")) for name in deck_server.SELFPULL_FILES}
        manifest_dict = {
            "files": {name: hashlib.sha256(content).hexdigest() for name, content in new_files.items()}
        }
        manifest_raw = json.dumps(manifest_dict).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()

        class _FakeResp(io.BytesIO):
            def __init__(self, data, status=200):
                super().__init__(data)
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()
                return False

        # 3. Manifest hash mismatch does not touch any files
        with mock.patch.object(deck_server, "DECK_DIR", deck_dir), \
             mock.patch.object(deck_server, "SELFPULL_ENABLED", True), \
             mock.patch.object(deck_server, "SELFPULL_MANIFEST_SHA256", ""), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open", return_value=_FakeResp(manifest_raw)):
            res = deck_server.do_action(
                {"action": "selfpull", "manifest_sha256": "0" * 64},
                auth_token=self.token,
            )
        self.assertEqual(res, {"ok": False, "err": "manifest sha256 mismatch"})

        # 4. File hash mismatch rejects update and preserves all original files
        def _tampered_open(url, timeout=20):
            fname = url.rsplit("/", 1)[-1]
            if fname == deck_server.SELFPULL_MANIFEST_NAME:
                return _FakeResp(manifest_raw)
            if fname == "index.html":
                return _FakeResp(b"TAMPERED_HTML")
            return _FakeResp(new_files[fname])

        with mock.patch.object(deck_server, "DECK_DIR", deck_dir), \
             mock.patch.object(deck_server, "SELFPULL_ENABLED", True), \
             mock.patch.object(deck_server, "SELFPULL_MANIFEST_SHA256", ""), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open", side_effect=_tampered_open):
            res = deck_server.do_action(
                {"action": "selfpull", "manifest_sha256": manifest_sha},
                auth_token=self.token,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["err"], "selfpull hash mismatch")
        for name in deck_server.SELFPULL_FILES:
            with open(os.path.join(deck_dir, name), "rb") as fh:
                self.assertEqual(fh.read(), b"ORIGINAL_" + name.encode("utf-8"))

        # 5. Oversized file rejects update and preserves all original files
        with mock.patch.object(deck_server, "DECK_DIR", deck_dir), \
             mock.patch.object(deck_server, "SELFPULL_ENABLED", True), \
             mock.patch.object(deck_server, "SELFPULL_MANIFEST_SHA256", ""), \
             mock.patch.object(deck_server, "SELFPULL_MAX_FILE_BYTES", 4), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open", side_effect=_tampered_open):
            res = deck_server.do_action(
                {"action": "selfpull", "manifest_sha256": manifest_sha},
                auth_token=self.token,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["err"], "selfpull file too large")
        for name in deck_server.SELFPULL_FILES:
            with open(os.path.join(deck_dir, name), "rb") as fh:
                self.assertEqual(fh.read(), b"ORIGINAL_" + name.encode("utf-8"))

        # 6. Verified manifest + matching files succeed via atomic os.replace
        def _valid_open(url, timeout=20):
            fname = url.rsplit("/", 1)[-1]
            if fname == deck_server.SELFPULL_MANIFEST_NAME:
                return _FakeResp(manifest_raw)
            return _FakeResp(new_files[fname])

        with mock.patch.object(deck_server, "DECK_DIR", deck_dir), \
             mock.patch.object(deck_server, "SELFPULL_ENABLED", True), \
             mock.patch.object(deck_server, "SELFPULL_MANIFEST_SHA256", manifest_sha), \
             mock.patch.object(deck_server._SELFPULL_OPENER, "open", side_effect=_valid_open), \
             mock.patch.object(deck_server.os, "replace", wraps=os.replace) as mock_replace:
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["pulled"]), len(deck_server.SELFPULL_FILES))
        self.assertEqual(mock_replace.call_count, len(deck_server.SELFPULL_FILES))
        for name in deck_server.SELFPULL_FILES:
            with open(os.path.join(deck_dir, name), "rb") as fh:
                self.assertEqual(fh.read(), new_files[name])
        leftovers = [f for f in os.listdir(deck_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
