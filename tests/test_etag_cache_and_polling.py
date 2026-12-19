#!/usr/bin/env python3
"""Tests for SQLite version ETag cache, 304 Not Modified, connection closing, and frontend visibility-aware polling."""

import json
import os
import re
import shutil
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


def _init_populated_db(db_path, wal=True):
    conn = sqlite3.connect(db_path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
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

    now = time.time()
    bssid = "aa:bb:cc:dd:ee:01"
    conn.execute(
        "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        (bssid, "TEST_NET", 6, 2437, -58, "WPA2", "TestVendor", now - 3600, now - 10),
    )
    conn.execute("INSERT OR REPLACE INTO watch VALUES (?,?)", ("w:" + bssid, now - 100))
    conn.execute("INSERT OR REPLACE INTO notes VALUES (?,?)", ("w:" + bssid, "known ap"))
    for i in range(10):
        conn.execute(
            "INSERT INTO rssi_hist VALUES (?,?,?)",
            ("w:" + bssid, now - (10 - i) * 60, -65 + i),
        )
    conn.execute(
        "INSERT INTO cells VALUES (?,?,?)",
        (now - 120, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])),
    )
    conn.execute("INSERT INTO phy VALUES (?,?)", (now - 60, -72.0))
    conn.execute("INSERT INTO mib VALUES (?,?)", (now - 60, json.dumps({"dl_bw": 50, "phich": "normal"})))
    conn.execute("INSERT INTO events VALUES (?,?,?,?)", (now - 90, "wd", "NEW_BSSID", bssid))
    conn.commit()
    conn.close()


PROJECTION_ENDPOINTS = [
    "/api/hists?mins=40",
    "/api/hist",
    "/api/field",
    "/api/insights",
    "/api/heat",
    "/api/lte_truth",
    "/api/contact?key=w:aa:bb:cc:dd:ee:01",
    "/api/meta",
]


class TestEtagCacheAndConnectionClosing(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_etag_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_populated_db(self.db_path, wal=True)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "etag-test-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.reset_projection_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.reset_projection_cache()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, headers=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _post(self, path, payload):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_all_eight_projection_endpoints_etag_and_304_bypass_queries(self):
        etags = {}
        for ep in PROJECTION_ENDPOINTS:
            code, body, hdrs = self._get(ep)
            self.assertEqual(code, 200, f"{ep} returned {code}")
            self.assertEqual(hdrs.get("Cache-Control"), "private, no-cache", f"{ep} Cache-Control mismatch")
            etag = hdrs.get("ETag")
            self.assertIsNotNone(etag, f"{ep} missing ETag")
            self.assertTrue(etag.startswith('W/"') and etag.endswith('"'), f"{ep} ETag not weak: {etag}")
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")
            # Valid JSON payload
            json.loads(body.decode("utf-8"))
            etags[ep] = etag

        # Second conditional request with If-None-Match must return 304 without calling s2_db()
        with mock.patch.object(deck_server, "s2_db", side_effect=AssertionError("s2_db must not be called on 304")):
            for ep in PROJECTION_ENDPOINTS:
                t0 = time.perf_counter()
                code, body, hdrs = self._get(ep, headers={"If-None-Match": etags[ep]})
                dt_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(code, 304, f"{ep} expected 304, got {code}")
                self.assertEqual(body, b"", f"{ep} 304 must have empty body")
                self.assertEqual(hdrs.get("Content-Length"), "0", f"{ep} 304 must have Content-Length: 0")
                self.assertEqual(hdrs.get("ETag"), etags[ep])
                self.assertEqual(hdrs.get("Cache-Control"), "private, no-cache")
                self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")
                self.assertLess(dt_ms, 50.0, f"{ep} 304 took {dt_ms:.2f} ms")

    def test_lru_cache_hit_serves_fresh_client_without_sqlite_and_bounds_size(self):
        code1, body1, hdrs1 = self._get("/api/meta")
        self.assertEqual(code1, 200)
        etag1 = hdrs1.get("ETag")

        # Fresh client (no If-None-Match) should hit the in-memory cache without touching s2_db()
        with mock.patch.object(deck_server, "s2_db", side_effect=AssertionError("s2_db must not be called on cache hit")):
            code2, body2, hdrs2 = self._get("/api/meta")
            self.assertEqual(code2, 200)
            self.assertEqual(body2, body1)
            self.assertEqual(hdrs2.get("ETag"), etag1)

        # Verify bounded LRU eviction at PROJECTION_CACHE_MAX (32)
        for i in range(deck_server.PROJECTION_CACHE_MAX + 10):
            deck_server._projection_cache_set(("/api/test", f"k={i}", "rev1"), b"{}")
        self.assertLessEqual(len(deck_server._PROJECTION_CACHE), deck_server.PROJECTION_CACHE_MAX)
        self.assertIsNone(deck_server._projection_cache_get(("/api/test", "k=0", "rev1")))
        self.assertEqual(
            deck_server._projection_cache_get(("/api/test", f"k={deck_server.PROJECTION_CACHE_MAX + 9}", "rev1")),
            b"{}",
        )

    def test_wal_write_invalidates_etag_immediately(self):
        code1, body1, hdrs1 = self._get("/api/meta")
        self.assertEqual(code1, 200)
        etag1 = hdrs1.get("ETag")
        data1 = json.loads(body1.decode("utf-8"))

        # Perform a WAL-mode write without checkpointing
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:aa:bb:cc:dd:ee:01", time.time(), -50))
        conn.commit()
        conn.close()

        # Conditional GET with old ETag must return 200 OK with fresh data and new ETag
        code2, body2, hdrs2 = self._get("/api/meta", headers={"If-None-Match": etag1})
        self.assertEqual(code2, 200)
        etag2 = hdrs2.get("ETag")
        self.assertNotEqual(etag2, etag1)
        data2 = json.loads(body2.decode("utf-8"))
        self.assertEqual(data2["hist_rows"], data1["hist_rows"] + 1)

    def test_sliding_window_time_bucket_invalidates_rev(self):
        base_t = 1700000040.0  # aligned to 60s boundary (1700000040 % 60 == 0)
        with mock.patch("deck_server.time.time", return_value=base_t):
            rev1 = deck_server.get_rfdb_rev(time_bucket_s=60)
        with mock.patch("deck_server.time.time", return_value=base_t + 30.0):
            rev2 = deck_server.get_rfdb_rev(time_bucket_s=60)
        with mock.patch("deck_server.time.time", return_value=base_t + 65.0):
            rev3 = deck_server.get_rfdb_rev(time_bucket_s=60)
        self.assertIsNotNone(rev1)
        self.assertEqual(rev1, rev2)
        self.assertNotEqual(rev1, rev3)

    def test_self_healing_missing_and_replaced_rfdb(self):
        # 1. Missing rf.db returns valid JSON without crashing
        missing_path = os.path.join(self.tmpdir, "does_not_exist.db")
        deck_server.RFDB = missing_path
        code, body, hdrs = self._get("/api/meta")
        self.assertEqual(code, 500)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIsNone(hdrs.get("ETag"))
        parsed = json.loads(body.decode("utf-8"))
        self.assertIn("error", parsed)

        # 2. Restore db and then atomically replace it on disk
        deck_server.RFDB = self.db_path
        code1, body1, hdrs1 = self._get("/api/meta")
        self.assertEqual(code1, 200)
        etag1 = hdrs1.get("ETag")

        replacement = os.path.join(self.tmpdir, "rf_new.db")
        _init_populated_db(replacement, wal=False)
        conn = sqlite3.connect(replacement)
        conn.execute("INSERT INTO watch VALUES (?,?)", ("w:11:22:33:44:55:66", time.time()))
        conn.commit()
        conn.close()
        os.replace(replacement, self.db_path)

        code2, body2, hdrs2 = self._get("/api/meta", headers={"If-None-Match": etag1})
        self.assertEqual(code2, 200)
        self.assertNotEqual(hdrs2.get("ETag"), etag1)
        data2 = json.loads(body2.decode("utf-8"))
        self.assertIn("w:11:22:33:44:55:66", data2["watch"])

    def test_no_rfdb_fd_leak_across_100_polls(self):
        def count_rfdb_fds():
            cnt = 0
            fd_dir = "/proc/self/fd"
            if not os.path.isdir(fd_dir):
                return 0
            for name in os.listdir(fd_dir):
                try:
                    target = os.readlink(os.path.join(fd_dir, name))
                    if self.db_path in target:
                        cnt += 1
                except OSError:
                    pass
            return cnt

        # Warm up reusable rev connection
        self._get("/api/meta")
        baseline = count_rfdb_fds()

        # Run 100 uncached projection polls by clearing cache each iteration
        for i in range(100):
            with deck_server._PROJECTION_CACHE_LOCK:
                deck_server._PROJECTION_CACHE.clear()
            ep = PROJECTION_ENDPOINTS[i % len(PROJECTION_ENDPOINTS)]
            code, _, _ = self._get(ep)
            self.assertEqual(code, 200)
        # Also call wifi_rows directly
        for _ in range(10):
            deck_server.wifi_rows(24)

        after = count_rfdb_fds()
        self.assertLessEqual(after - baseline, 1, f"FD leak detected: baseline={baseline}, after={after}")

    def test_non_projection_routes_retain_no_store_and_security_headers(self):
        for ep in ("/api/estate", "/api/telemetry", "/api/logs"):
            code, _, hdrs = self._get(ep)
            self.assertEqual(code, 200, f"{ep} returned {code}")
            self.assertEqual(hdrs.get("Cache-Control"), "no-store", f"{ep} must retain no-store")
            self.assertIsNone(hdrs.get("ETag"), f"{ep} must not set ETag")
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")

        code, _, hdrs = self._post("/api/action", {"action": "watch_add", "key": "w:ff:ee:dd:cc:bb:aa"})
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIsNone(hdrs.get("ETag"))

        # Missing key on /api/contact still returns 400 with no-store
        code, _, hdrs = self._get("/api/contact")
        self.assertEqual(code, 400)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")

    def test_frontend_conditional_fetch_and_visibility_gating_is_es5(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn("function fetchJSONIfChanged(", html_src)
        self.assertIn('"If-None-Match"', html_src)
        self.assertIn("r.status===304", html_src)
        self.assertIn("function isPageVisible()", html_src)
        self.assertIn('document.visibilityState!=="hidden"', html_src)
        self.assertIn('addEventListener("visibilitychange"', html_src)

        # Extract our helper snippet and ensure no ES6+ syntax
        m = re.search(r"var _ETAG_CACHE=\{\};.*?var M=null", html_src, re.S)
        self.assertIsNotNone(m)
        snippet = m.group(0)
        for forbidden in ("=>", "const ", "let ", "async ", "await ", "?."):
            self.assertNotIn(forbidden, snippet, f"Non-ES5 token {forbidden!r} found in helper")


if __name__ == "__main__":
    unittest.main()
