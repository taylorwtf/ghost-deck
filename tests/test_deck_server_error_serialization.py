#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck API JSON error serialization and HTTP 500 handling."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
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

    def test_field_empty_zero_byte_and_corrupt_rfdb_degrade_cleanly(self):
        """GET /api/field returns 200 empty bundle on 0-byte rf.db and non-poisoning 503 on corrupt rf.db."""
        zero_db = os.path.join(self.tmpdir, "zero_rf.db")
        open(zero_db, "wb").close()

        corrupt_db = os.path.join(self.tmpdir, "corrupt_rf.db")
        with open(corrupt_db, "wb") as fh:
            fh.write(b"not a valid sqlite database file at all")

        orig_rfdb = deck_server.RFDB
        try:
            deck_server.RFDB = zero_db
            deck_server.invalidate_field_cache()
            status, body, headers = self._get("/api/field")
            self.assertEqual(status, 200)
            self._assert_security_and_json_headers(headers, cache_control="no-cache")
            parsed = json.loads(body)
            self.assertEqual(parsed["keys"], [])
            self.assertEqual(parsed["evts"], [])
            self.assertEqual(parsed["watch"], [])
            self.assertEqual(parsed["mins"], 1440)

            deck_server.RFDB = corrupt_db
            deck_server.invalidate_field_cache()
            with self.assertLogs("deck_server", level="WARNING") as cm:
                status, body, headers = self._get("/api/field")
            self.assertEqual(status, 503)
            self._assert_security_and_json_headers(headers, cache_control="no-store")
            self.assertEqual(
                json.loads(body),
                {"error": "field database temporarily unavailable"},
            )
            self.assertTrue(any("/api/field" in msg for msg in cm.output))

            # Direct field_bundle() still degrades cleanly to an empty bundle on corrupt rf.db.
            direct = deck_server.field_bundle()
            self.assertEqual(direct["keys"], [])
            self.assertEqual(direct["evts"], [])
            self.assertEqual(direct["watch"], [])
            self.assertEqual(direct["mins"], 1440)
        finally:
            deck_server.RFDB = orig_rfdb
            deck_server.invalidate_field_cache()

    def test_field_null_rssi_sharing_minute_bucket_with_numeric_sample(self):
        """NULL rssi_hist.v sharing a minute bucket with a numeric sample does not crash or corrupt."""
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:01"
        key = "w:" + bssid
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "BucketAP", 6, "2437", -60, "WPA2", "Vendor", now - 600, now),
        )
        # Three distinct minutes with valid samples; minute -180s has numeric then NULL,
        # minute -120s has NULL then numeric, minute -60s has numeric + NaN/Inf/non-numeric.
        conn.executemany(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            [
                (key, now - 180, -65),
                (key, now - 180, None),
                (key, now - 120, None),
                (key, now - 120, -60),
                (key, now - 60, -70),
                (key, now - 60, float("nan")),
                (key, now - 60, float("inf")),
                (key, now - 60, float("-inf")),
                (key, now - 60, "bad"),
            ],
        )
        conn.commit()
        conn.close()

        status, body, headers = self._get("/api/field")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        parsed = json.loads(body)
        self.assertEqual(len(parsed["keys"]), 1)
        entry = parsed["keys"][0]
        self.assertEqual(entry["k"], key)
        self.assertEqual(len(entry["row"]), 1440)
        non_blank = [ch for ch in entry["row"] if ch != " "]
        self.assertEqual(
            sorted(non_blank),
            sorted([chr(-65 + 143), chr(-60 + 143), chr(-70 + 143)]),
        )

    def test_field_null_rssi_in_own_minute_bucket_is_skipped_without_fabrication(self):
        """NULL rssi_hist.v in its own minute bucket is skipped cleanly without fabricating RSSI."""
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:02"
        key = "w:" + bssid
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "SoloNullAP", 11, "2462", -55, "WPA2", "Vendor", now - 600, now),
        )
        # 3 valid minutes plus 1 isolated NULL minute and 1 isolated Inf minute.
        conn.executemany(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            [
                (key, now - 300, -55),
                (key, now - 240, None),
                (key, now - 180, -62),
                (key, now - 120, float("inf")),
                (key, now - 60, -68),
            ],
        )
        conn.commit()
        conn.close()

        status, body, headers = self._get("/api/field")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers, cache_control="no-cache")
        parsed = json.loads(body)
        self.assertEqual(len(parsed["keys"]), 1)
        entry = parsed["keys"][0]
        self.assertEqual(entry["k"], key)
        non_blank = [ch for ch in entry["row"] if ch != " "]
        # Exactly 3 non-blank samples; the NULL and Inf buckets remain blank (" ").
        self.assertEqual(len(non_blank), 3)
        self.assertEqual(
            sorted(non_blank),
            sorted([chr(-55 + 143), chr(-62 + 143), chr(-68 + 143)]),
        )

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
        self._assert_security_and_json_headers(headers)
        meta = json.loads(body)
        self.assertIn("watch", meta)
        self.assertIn("occ", meta)
        self.assertIn("presence_1h", meta)
        self.assertIn("hist_rows", meta)

        status, body, headers = self._get("/api/contact?key=w:11:22:33:44:55:66")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers)
        contact = json.loads(body)
        self.assertEqual(contact["key"], "w:11:22:33:44:55:66")
        self.assertIn("hist", contact)

        status, body, headers = self._get("/api/hists")
        self.assertEqual(status, 200)
        self._assert_security_and_json_headers(headers)
        hists = json.loads(body)
        self.assertIsInstance(hists, dict)


if __name__ == "__main__":
    unittest.main()
