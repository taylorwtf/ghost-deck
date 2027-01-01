#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck API JSON error serialization and HTTP 500 handling."""

import json
import os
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

    def _post(self, path, raw_body):
        if isinstance(raw_body, (dict, list)):
            data = json.dumps(raw_body).encode("utf-8")
        elif isinstance(raw_body, str):
            data = raw_body.encode("utf-8")
        else:
            data = raw_body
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

    def test_post_routes_separate_invalid_json_400_from_sanitized_500(self):
        """POST /api/operator/select, /api/verify, and /api/action return 400 on bad JSON and sanitized 500 on internal errors."""
        for path in ("/api/operator/select", "/api/verify", "/api/action"):
            with self.subTest(kind="invalid_json", path=path):
                status, body, headers = self._post(path, "{not valid json")
                self.assertEqual(status, 400)
                self._assert_security_and_json_headers(headers)
                parsed = json.loads(body)
                self.assertFalse(parsed["ok"])
                self.assertIn("err", parsed)

        leak_exc = RuntimeError('secret-internal "/root/deck/private.db" detail')
        internal_cases = (
            ("/api/operator/select", {"portrait": "/assets/operator_hud.png"}, "deck_server._validate_op_asset"),
            ("/api/verify", {"name": "foo.csv", "sha": "abc"}, "deck_server.vault_verify"),
            ("/api/action", {"action": "baseline"}, "deck_server.do_action"),
        )
        for path, payload, target in internal_cases:
            with self.subTest(kind="internal_500", path=path):
                with mock.patch(target, side_effect=leak_exc), \
                     self.assertLogs("deck_server", level="ERROR") as cm:
                    status, body, headers = self._post(path, payload)
                self.assertEqual(status, 500)
                self._assert_security_and_json_headers(headers)
                parsed = json.loads(body)
                self.assertEqual(parsed, {"ok": False, "err": "internal server error"})
                self.assertNotIn("secret-internal", body)
                self.assertNotIn("/root/deck", body)
                self.assertTrue(any("secret-internal" in msg for msg in cm.output))

    def test_ha_proxy_export_streams_and_readf_sanitize_raw_exceptions(self):
        """ha_proxy 502, iter_csv_export, iter_geojson_export, and _read_allowed_state_file do not leak raw exceptions."""
        # 1) ha_proxy unexpected exception -> 502 sanitized JSON
        with mock.patch.object(deck_server, "_read_ha_token", return_value="ha-tok"), \
             mock.patch.object(
                 deck_server._HA_PROXY_OPENER,
                 "open",
                 side_effect=RuntimeError("secret-ha-upstream-host:8123 exploded"),
             ), \
             self.assertLogs("deck_server", level="ERROR") as cm_ha:
            status, body, headers = self._get("/ham/api/states")
        self.assertEqual(status, 502)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"ok": False, "err": "upstream request failed"})
        self.assertNotIn("secret-ha-upstream-host", body)
        self.assertTrue(any("secret-ha-upstream-host" in msg for msg in cm_ha.output))

        # 2) iter_csv_export and iter_geojson_export -> sanitized stream errors
        with mock.patch.object(deck_server, "s2_db", side_effect=sqlite3.OperationalError("secret /root/deck/rf.db locked")), \
             self.assertLogs("deck_server", level="ERROR") as cm_csv:
            csv_out = "".join(deck_server.iter_csv_export("wifi"))
        self.assertEqual(csv_out, "# export unavailable")
        self.assertNotIn("/root/deck/rf.db", csv_out)
        self.assertTrue(any("secret /root/deck/rf.db locked" in msg for msg in cm_csv.output))

        with mock.patch.object(deck_server, "s2_db", side_effect=sqlite3.OperationalError("secret /root/deck/rf.db locked")), \
             self.assertLogs("deck_server", level="ERROR") as cm_geo:
            geo_out = "".join(deck_server.iter_geojson_export())
        geo_parsed = json.loads(geo_out)
        self.assertEqual(geo_parsed, {"type": "FeatureCollection", "features": [], "meta": {"err": "export unavailable"}})
        self.assertNotIn("/root/deck/rf.db", geo_out)
        self.assertTrue(any("secret /root/deck/rf.db locked" in msg for msg in cm_geo.output))

        # 3) _read_allowed_state_file -> sanitized OSError
        adb_root = os.path.join(self.tmpdir, "adb_err")
        os.makedirs(os.path.join(adb_root, "edge-core"), exist_ok=True)
        with mock.patch.object(
            deck_server.os,
            "open",
            side_effect=PermissionError("[Errno 13] Permission denied: '/data/adb/edge-core/lte_state.json'"),
        ), self.assertLogs("deck_server", level="ERROR") as cm_rf:
            rf_res = deck_server._read_allowed_state_file("edge-core/lte_state.json", base_dir=adb_root)
        self.assertEqual(rf_res, {"ok": False, "err": "failed to read state file"})
        self.assertNotIn("/data/adb/edge-core", rf_res["err"])
        self.assertTrue(any("lte_state.json" in msg for msg in cm_rf.output))


if __name__ == "__main__":
    unittest.main()
