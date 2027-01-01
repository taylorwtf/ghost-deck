#!/usr/bin/env python3
"""Tests for bounded graph snapshot ETag caching, invalidation, LRU eviction, and ES5 304 polling."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:  # pragma: no cover
    HAS_PLAYWRIGHT = False

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_graph_wal_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi (
            bssid TEXT PRIMARY KEY,
            ssid TEXT,
            chan INT,
            mhz INT,
            rssi INT,
            cipher TEXT,
            vendor TEXT,
            first REAL,
            last REAL
        );
        CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT, node_id TEXT NOT NULL DEFAULT 'tb-x704v');
        CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL);
        CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT);
        CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT);
        CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT);
        CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT);
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last);
        """
    )
    conn.execute(rfdb_fleet.RSSI_HIST_KEYS_DDL)
    for ddl in rfdb_fleet.RSSI_HIST_KEYS_INDEX_DDLS:
        conn.execute(ddl)
    conn.execute(rfdb_fleet.RSSI_HIST_KEYS_TRIGGER_DDL)

    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "CORP_AP", 6, 2437, -54, "WPA2", "VendorA", now - 7200, now - 5),
    )
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:02", "GUEST_5G", 36, 5180, -67, "WPA2", "VendorB", now - 3600, now - 10),
    )
    for i in range(12):
        ts = now - (12 - i) * 60.0
        conn.execute("INSERT INTO rssi_hist (ts, key, v) VALUES (?,?,?)", (ts, "w:aa:bb:cc:dd:ee:01", -60 + (i % 5)))
        conn.execute("INSERT INTO rssi_hist (ts, key, v) VALUES (?,?,?)", (ts, "w:aa:bb:cc:dd:ee:02", -70 + (i % 4)))
        conn.execute("INSERT INTO phy (ts, rssi) VALUES (?,?)", (ts, -68 + (i % 3)))
    conn.execute(
        "INSERT INTO cells (ts, sim, data) VALUES (?,?,?)",
        (now - 120, "ABSENT", json.dumps([{"pci": 101, "earfcn": 600, "rsrp": -78}])),
    )
    conn.execute("INSERT INTO watch (key, ts) VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", now - 60))
    conn.execute("INSERT INTO notes (key, txt) VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", "initial note"))
    conn.commit()
    conn.close()


class _MockHAHandler(BaseHTTPRequestHandler):
    states_payload = [
        {"entity_id": "light.desk", "state": "on", "attributes": {"brightness": 180}},
    ]

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            body = json.dumps(self.states_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class TestGraphEtagSnapshotCacheServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_etag_srv_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_graph_wal_db(self.db_path)

        self.ha_token_file = os.path.join(self.tmpdir, "ha.token")
        with open(self.ha_token_file, "w", encoding="utf-8") as fh:
            fh.write("test-ha-token")

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()

        self.token = "test-graph-etag-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_ha_url = deck_server.HA_URL
        self._orig_ha_tok = deck_server.HA_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_srv.server_address[1]}"
        deck_server.HA_TOKEN_FILE = self.ha_token_file
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        self.httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.HA_URL = self._orig_ha_url
        deck_server.HA_TOKEN_FILE = self._orig_ha_tok
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, if_none_match=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        req = urllib.request.Request(self.base_url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def test_all_seven_tracked_endpoints_emit_etag_no_cache_and_304(self):
        endpoints = [
            "/api/field",
            "/ham/api/states?scope=map",
            "/api/hists?mins=1440",
            "/api/hist",
            "/api/insights",
            "/api/contact?key=w:aa:bb:cc:dd:ee:01",
            "/api/meta",
        ]
        for path in endpoints:
            with self.subTest(path=path):
                status1, body1, hdrs1 = self._get(path)
                self.assertEqual(status1, 200)
                self.assertGreater(len(body1), 0)
                etag1 = hdrs1.get("etag", "")
                self.assertRegex(etag1, r'^"[0-9a-f]{64}"$')
                self.assertEqual(hdrs1.get("cache-control"), "no-cache")

                status2, body2, hdrs2 = self._get(path, if_none_match=etag1)
                self.assertEqual(status2, 304)
                self.assertEqual(body2, b"")
                self.assertEqual(hdrs2.get("etag"), etag1)
                self.assertEqual(hdrs2.get("cache-control"), "no-cache")

    def test_unchanged_polls_over_1s_apart_return_304_without_sqlite_queries(self):
        orig_s2_db = deck_server.s2_db
        open_counts = {"n": 0}

        def counting_s2_db():
            open_counts["n"] += 1
            return orig_s2_db()

        with mock.patch.object(deck_server, "s2_db", side_effect=counting_s2_db):
            st_h1, _, hdr_h1 = self._get("/api/hists?mins=1440")
            self.assertEqual(st_h1, 200)
            etag_h1 = hdr_h1["etag"]

            st_i1, _, hdr_i1 = self._get("/api/insights")
            self.assertEqual(st_i1, 200)
            etag_i1 = hdr_i1["etag"]

            opens_after_cold = open_counts["n"]
            self.assertGreaterEqual(opens_after_cold, 2)

            time.sleep(1.15)

            st_h2, body_h2, hdr_h2 = self._get("/api/hists?mins=1440", if_none_match=etag_h1)
            st_i2, body_i2, hdr_i2 = self._get("/api/insights", if_none_match=etag_i1)

            self.assertEqual(st_h2, 304)
            self.assertEqual(body_h2, b"")
            self.assertEqual(hdr_h2["etag"], etag_h1)

            self.assertEqual(st_i2, 304)
            self.assertEqual(body_i2, b"")
            self.assertEqual(hdr_i2["etag"], etag_i1)

            self.assertEqual(open_counts["n"], opens_after_cold)

    def test_writes_invalidate_cached_snapshots_and_produce_new_etag(self):
        # Prime caches
        st_c1, body_c1, hdr_c1 = self._get("/api/contact?key=w:aa:bb:cc:dd:ee:01")
        st_m1, _, hdr_m1 = self._get("/api/meta")
        st_h1, _, hdr_h1 = self._get("/api/hists?mins=1440")
        self.assertEqual((st_c1, st_m1, st_h1), (200, 200, 200))
        self.assertEqual(json.loads(body_c1)["note"], "initial note")

        # 1. note_set invalidates /api/contact
        res = deck_server.do_action(
            {"action": "note_set", "key": "w:aa:bb:cc:dd:ee:01", "txt": "updated note"},
            auth_token=self.token,
        )
        self.assertTrue(res.get("ok"))
        st_c2, body_c2, hdr_c2 = self._get("/api/contact?key=w:aa:bb:cc:dd:ee:01", if_none_match=hdr_c1["etag"])
        self.assertEqual(st_c2, 200)
        self.assertNotEqual(hdr_c2["etag"], hdr_c1["etag"])
        self.assertEqual(json.loads(body_c2)["note"], "updated note")

        # 2. watch_del invalidates /api/meta and /api/contact
        res = deck_server.do_action(
            {"action": "watch_del", "key": "w:aa:bb:cc:dd:ee:01"},
            auth_token=self.token,
        )
        self.assertTrue(res.get("ok"))
        st_m2, body_m2, hdr_m2 = self._get("/api/meta", if_none_match=hdr_m1["etag"])
        self.assertEqual(st_m2, 200)
        self.assertNotEqual(hdr_m2["etag"], hdr_m1["etag"])
        self.assertNotIn("w:aa:bb:cc:dd:ee:01", json.loads(body_m2)["watch"])

        # 3. External SQLite write to rf.db invalidates /api/hists?mins=1440 via fingerprint
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO rssi_hist (ts, key, v) VALUES (?,?,?)",
            (time.time(), "w:aa:bb:cc:dd:ee:01", -42),
        )
        conn.commit()
        conn.close()

        st_h2, body_h2, hdr_h2 = self._get("/api/hists?mins=1440", if_none_match=hdr_h1["etag"])
        self.assertEqual(st_h2, 200)
        self.assertNotEqual(hdr_h2["etag"], hdr_h1["etag"])
        self.assertIn("w:aa:bb:cc:dd:ee:01", json.loads(body_h2))

        # 4. fleet_ingest invalidates caches
        st_h3, _, hdr_h3 = self._get("/api/hists?mins=1440")
        self.assertEqual(st_h3, 200)
        ingest_res = deck_server.fleet_ingest(
            {
                "node_id": "sensor-alpha",
                "role": "sensor",
                "ts": time.time(),
                "rssi_hist": [
                    {"ts": time.time(), "key": "w:aa:bb:cc:dd:ee:99", "v": -51},
                ],
            }
        )
        self.assertTrue(ingest_res.get("ok"))
        st_h4, body_h4, hdr_h4 = self._get("/api/hists?mins=1440", if_none_match=hdr_h3["etag"])
        self.assertEqual(st_h4, 200)
        self.assertNotEqual(hdr_h4["etag"], hdr_h3["etag"])
        self.assertIn("w:aa:bb:cc:dd:ee:99", json.loads(body_h4))

    def test_hist_cold_lock_error_returns_503_and_recovers_without_poisoning(self):
        with mock.patch.object(
            deck_server,
            "s2_db",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            with self.assertLogs("deck_server", level="WARNING") as cm:
                status1, body1, hdrs1 = self._get("/api/hist")

        self.assertEqual(status1, 503)
        self.assertEqual(hdrs1.get("cache-control"), "no-store")
        self.assertEqual(
            json.loads(body1.decode("utf-8")),
            {"error": "history database temporarily unavailable"},
        )
        self.assertTrue(any("/api/hist" in msg for msg in cm.output))
        self.assertEqual(deck_server._GRAPH_SNAPSHOT_CACHE.stats("hist"), 0)

        # Once the lock clears, /api/hist recovers immediately with real data
        status2, body2, hdrs2 = self._get("/api/hist")
        self.assertEqual(status2, 200)
        self.assertEqual(hdrs2.get("cache-control"), "no-cache")
        parsed2 = json.loads(body2.decode("utf-8"))
        self.assertEqual(len(parsed2["phy"]), 12)
        self.assertEqual(len(parsed2["cellcounts"]), 1)
        self.assertEqual(deck_server._GRAPH_SNAPSHOT_CACHE.stats("hist"), 1)

    def test_hist_uninitialized_db_returns_200_empty_bundle(self):
        empty_db = os.path.join(self.tmpdir, "empty_rf.db")
        sqlite3.connect(empty_db).close()
        deck_server.RFDB = empty_db
        deck_server.invalidate_graph_snapshot_cache()

        status, body, hdrs = self._get("/api/hist")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-cache")
        self.assertEqual(
            json.loads(body.decode("utf-8")),
            {"phy": [], "cellcounts": [], "events": []},
        )

    def test_hist_bundle_default_fallback_returns_empty_on_db_error(self):
        with mock.patch.object(
            deck_server,
            "s2_db",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            result = deck_server.hist_bundle()
        self.assertEqual(result, {"phy": [], "cellcounts": [], "events": []})

    def test_stage2_emits_etag_no_cache_and_honors_if_none_match(self):
        deck_server.invalidate_s2_cache()
        status1, body1, hdrs1 = self._get("/api/stage2")
        self.assertEqual(status1, 200)
        self.assertGreater(len(body1), 0)
        etag1 = hdrs1.get("etag", "")
        self.assertRegex(etag1, r'^"[0-9a-f]{64}"$')
        self.assertEqual(hdrs1.get("cache-control"), "no-cache")

        for inm in (etag1, f"W/{etag1}", f'"deadbeef", {etag1}', "*"):
            with self.subTest(if_none_match=inm):
                st304, b304, h304 = self._get("/api/stage2", if_none_match=inm)
                self.assertEqual(st304, 304)
                self.assertEqual(b304, b"")
                self.assertEqual(h304.get("etag"), etag1)
                self.assertEqual(h304.get("cache-control"), "no-cache")

        # Node-scoped /api/stage2?node_id=... also emits ETag and honors If-None-Match
        st_n1, b_n1, h_n1 = self._get("/api/stage2?node_id=tb-x704v")
        self.assertEqual(st_n1, 200)
        self.assertGreater(len(b_n1), 0)
        etag_n1 = h_n1.get("etag", "")
        self.assertRegex(etag_n1, r'^"[0-9a-f]{64}"$')
        self.assertEqual(h_n1.get("cache-control"), "no-cache")
        st_n2, b_n2, h_n2 = self._get("/api/stage2?node_id=tb-x704v", if_none_match=etag_n1)
        self.assertEqual(st_n2, 304)
        self.assertEqual(b_n2, b"")
        self.assertEqual(h_n2.get("etag"), etag_n1)

        # In-process fleet_ingest invalidates /api/stage2 and produces a fresh ETag
        ingest_res = deck_server.fleet_ingest(
            {
                "node_id": "sensor-s2",
                "role": "sensor",
                "ts": time.time(),
                "wifi": [
                    {
                        "bssid": "aa:bb:cc:dd:ee:77",
                        "ssid": "NEW_STAGE2_AP",
                        "chan": 1,
                        "mhz": 2412,
                        "rssi": -49,
                        "cipher": "WPA2",
                        "vendor": "VendorS2",
                        "first": time.time() - 5,
                        "last": time.time(),
                    }
                ],
            }
        )
        self.assertTrue(ingest_res.get("ok"))
        st2, body2, hdrs2 = self._get("/api/stage2", if_none_match=etag1)
        self.assertEqual(st2, 200)
        self.assertNotEqual(hdrs2.get("etag"), etag1)
        self.assertEqual(hdrs2.get("cache-control"), "no-cache")
        self.assertIn(b"NEW_STAGE2_AP", body2)

    def test_send_file_range_matches_weak_list_and_wildcard_etags(self):
        status1, body1, hdrs1 = self._get("/assets/operator_hud.webp")
        self.assertEqual(status1, 200)
        self.assertGreater(len(body1), 16)
        etag = hdrs1.get("etag", "")
        self.assertTrue(etag)

        for inm in (etag, f"W/{etag}", f'"stale-tag", {etag}', "*"):
            with self.subTest(if_none_match=inm):
                st304, b304, h304 = self._get("/assets/operator_hud.webp", if_none_match=inm)
                self.assertEqual(st304, 304)
                self.assertEqual(b304, b"")
                self.assertEqual(h304.get("etag"), etag)

        # Range request bypasses 304 even when If-None-Match matches
        req = urllib.request.Request(
            self.base_url + "/assets/operator_hud.webp",
            headers={
                "Authorization": f"Bearer {self.token}",
                "If-None-Match": etag,
                "Range": "bytes=0-15",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(len(resp.read()), 16)


class TestGraphSnapshotCacheLRUAndConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lru_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        with open(self.db_path, "wb") as fh:
            fh.write(b"stub-db")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_lru_eviction_bounds_memory_and_preserves_mru(self):
        cache = deck_server._GraphSnapshotCache(limits={"contact": 3}, max_age=60.0)
        builds = []

        def make_builder(k):
            def _b():
                builds.append(k)
                return {"k": k}
            return _b

        cache.get_or_build("contact", ("k1",), make_builder("k1"), rfdb=self.db_path)
        cache.get_or_build("contact", ("k2",), make_builder("k2"), rfdb=self.db_path)
        cache.get_or_build("contact", ("k3",), make_builder("k3"), rfdb=self.db_path)
        self.assertEqual(cache.stats("contact"), 3)

        # Touch k1 so k2 becomes LRU
        cache.get_or_build("contact", ("k1",), make_builder("k1"), rfdb=self.db_path)
        self.assertEqual(builds, ["k1", "k2", "k3"])

        # Insert k4 -> evicts k2
        cache.get_or_build("contact", ("k4",), make_builder("k4"), rfdb=self.db_path)
        self.assertEqual(cache.stats("contact"), 3)

        # k1 should still hit, k2 should miss and rebuild
        cache.get_or_build("contact", ("k1",), make_builder("k1"), rfdb=self.db_path)
        self.assertEqual(builds, ["k1", "k2", "k3", "k4"])
        cache.get_or_build("contact", ("k2",), make_builder("k2"), rfdb=self.db_path)
        self.assertEqual(builds, ["k1", "k2", "k3", "k4", "k2"])
        self.assertEqual(cache.stats("contact"), 3)

    def test_window_max_age_expiry_triggers_rebuild(self):
        cache = deck_server._GraphSnapshotCache(limits={"insights": 2}, max_age=0.05)
        calls = {"n": 0}

        def builder():
            calls["n"] += 1
            return {"n": calls["n"]}

        _, et1 = cache.get_or_build("insights", (self.db_path,), builder, rfdb=self.db_path)
        _, et2 = cache.get_or_build("insights", (self.db_path,), builder, rfdb=self.db_path)
        self.assertEqual(et1, et2)
        self.assertEqual(calls["n"], 1)

        time.sleep(0.08)
        _, et3 = cache.get_or_build("insights", (self.db_path,), builder, rfdb=self.db_path)
        self.assertNotEqual(et3, et1)
        self.assertEqual(calls["n"], 2)

    def test_single_flight_and_concurrent_invalidation_do_not_cache_stale(self):
        cache = deck_server._GraphSnapshotCache(limits={"meta": 4}, max_age=60.0)
        entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def slow_builder():
            calls["n"] += 1
            entered.set()
            release.wait(timeout=5.0)
            return {"v": calls["n"]}

        results = []
        errors = []

        def worker():
            try:
                results.append(cache.get_or_build("meta", (self.db_path,), slow_builder, rfdb=self.db_path))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        self.assertTrue(entered.wait(timeout=5.0))
        t2.start()
        time.sleep(0.05)

        # Invalidate while in-flight build is running
        cache.invalidate(("meta",))
        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(calls["n"], 1)
        # Because invalidation occurred mid-flight, stale result must NOT be stored
        self.assertEqual(cache.stats("meta"), 0)

        # Next request must rebuild fresh
        cache.get_or_build("meta", (self.db_path,), lambda: {"v": 2}, rfdb=self.db_path)
        self.assertEqual(cache.stats("meta"), 1)


class TestIndexHtmlES5AndConditionalPolling(unittest.TestCase):
    def test_index_html_strict_es5_with_acorn(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)
        acorn_bin = "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            for idx, sc in enumerate(scripts):
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=sc,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Script block {idx} failed Chrome 56 ES5 parse:\n{proc.stderr}",
                )

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_all_six_polling_paths_send_if_none_match_and_short_circuit_304(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pw_etag_")
        db_path = os.path.join(tmpdir, "rf.db")
        _init_graph_wal_db(db_path)
        orig_rfdb = deck_server.RFDB
        orig_tok = deck_server.AUTH_TOKEN
        deck_server.RFDB = db_path
        deck_server.AUTH_TOKEN = "pw-etag-token"
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.add_init_script(
                    """
                    window.WebSocket = function() {
                        this.readyState = 1;
                        this.close = function() {};
                        this.send = function() {};
                    };
                    """
                )

                # Track requests and responses per endpoint
                req_log = []

                def on_response(resp):
                    if "/api/" in resp.url:
                        req_log.append({
                            "path": resp.url.split(f":{port}", 1)[-1],
                            "status": resp.status,
                            "inm": resp.request.headers.get("if-none-match"),
                            "etag": resp.headers.get("etag"),
                        })

                page.route("**/api/acks*", lambda route: route.abort())
                page.route("**/api/stage2*", lambda route: route.abort())
                page.on("response", on_response)

                page.goto(f"http://127.0.0.1:{port}/?boot=0&deck_token=pw-etag-token", wait_until="domcontentloaded")
                page.evaluate(
                    """
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    var auth = document.getElementById('deckAuthOverlay');
                    if (auth) auth.style.display = 'none';
                    M = { state: { lte: 'STANDBY', wifi: 'SCANNING', lte_cells: [] }, wifi: [], watchdog: { alerts: [] } };
                    """
                )

                # 1. Cold fetches across all 6 paths
                page.evaluate(
                    """
                    (function() {
                        if (typeof fetchACKS === 'function') fetchACKS = function() {};
                        if (typeof poll === 'function') poll = function() {};
                        window._cnt = { render: 0, drawFx2: 0, loadGraph: 0, drawSigLab: 0, buildField: 0, drawDW: 0, lsIns: 0 };
                        var _origRender = render; render = function() { window._cnt.render++; return _origRender.apply(this, arguments); };
                        var _origFx2 = drawFx2; drawFx2 = function() { window._cnt.drawFx2++; return _origFx2.apply(this, arguments); };
                        if (typeof loadGraph === 'function') {
                            var _origLG = loadGraph; loadGraph = function() { window._cnt.loadGraph++; return _origLG.apply(this, arguments); };
                        }
                        var _origSL = drawSigLab; drawSigLab = function() { window._cnt.drawSigLab++; return _origSL.apply(this, arguments); };
                        var _origBF = buildField; buildField = function() { window._cnt.buildField++; return _origBF.apply(this, arguments); };
                        var _origDW = drawDW; drawDW = function() { window._cnt.drawDW++; return _origDW.apply(this, arguments); };
                        var _origSetItem = Storage.prototype.setItem;
                        Storage.prototype.setItem = function(k, v) {
                            if (k === 'deck_swr_ins_v1') window._cnt.lsIns++;
                            return _origSetItem.call(this, k, v);
                        };
                    })();
                    """
                )

                # Trigger initial cold fetches
                page.evaluate(
                    """
                    fetchHist();
                    fetchINS();
                    fm('graph');
                    openDrawer('w:aa:bb:cc:dd:ee:01');
                    FNEXT = 0;
                    loadField();
                    """
                )
                page.wait_for_timeout(800)

                # Snapshot counters after initial 200s
                before = page.evaluate(
                    "({ cnt: Object.assign({}, window._cnt), rev: HISTS_REV, etags: Object.keys(_API_ETAGS) })"
                )
                self.assertGreaterEqual(len(before["etags"]), 6, f"Expected 6 cached ETags, got {before['etags']}")

                # 2. Trigger second round of polls — all 6 must send If-None-Match and receive HTTP 304
                req_log.clear()
                page.evaluate(
                    """
                    fetchHist();
                    fetchINS();
                    fm('graph');
                    openDrawer('w:aa:bb:cc:dd:ee:01', { refresh: true });
                    FNEXT = 0;
                    loadField();
                    """
                )
                page.wait_for_timeout(800)

                after = page.evaluate("({ cnt: Object.assign({}, window._cnt), rev: HISTS_REV })")

                expected_paths = {
                    "/api/hist",
                    "/api/insights",
                    "/api/meta",
                    "/api/hists?mins=1440",
                    "/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01",
                    "/api/field",
                }
                seen_304 = {
                    r["path"]: r
                    for r in req_log
                    if r["path"] in expected_paths
                }
                self.assertEqual(set(seen_304.keys()), expected_paths, f"Logged requests: {req_log}")
                for p, rec in seen_304.items():
                    self.assertEqual(rec["status"], 304, f"Expected 304 on {p}, got {rec}")
                    self.assertTrue(rec["inm"], f"Expected If-None-Match on {p}, got {rec}")

                # Verify zero redraws, zero HISTS_REV increments, zero localStorage rewrites on 304
                self.assertEqual(after["rev"], before["rev"])
                self.assertEqual(after["cnt"]["lsIns"], before["cnt"]["lsIns"])
                self.assertEqual(after["cnt"]["drawFx2"], before["cnt"]["drawFx2"])
                self.assertEqual(after["cnt"]["loadGraph"], before["cnt"]["loadGraph"])
                self.assertEqual(after["cnt"]["drawSigLab"], before["cnt"]["drawSigLab"])
                self.assertEqual(after["cnt"]["buildField"], before["cnt"]["buildField"])
                self.assertEqual(after["cnt"]["drawDW"], before["cnt"]["drawDW"])
                self.assertEqual(after["cnt"]["render"], before["cnt"]["render"])

                # 3. Switching to a different contact drawer must fetch 200 and display the new contact
                page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:02');")
                page.wait_for_timeout(400)
                drawer_key = page.evaluate("DW && DW.key")
                self.assertEqual(drawer_key, "w:aa:bb:cc:dd:ee:02")

                self.assertEqual(page_errors, [])
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.RFDB = orig_rfdb
            deck_server.AUTH_TOKEN = orig_tok
            deck_server.invalidate_field_cache()
            deck_server.invalidate_graph_snapshot_cache()
            shutil.rmtree(tmpdir, ignore_errors=True)

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_meta_304_refreshes_open_contact_drawer_without_main_render(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pw_meta304_")
        db_path = os.path.join(tmpdir, "rf.db")
        _init_graph_wal_db(db_path)
        orig_rfdb = deck_server.RFDB
        orig_tok = deck_server.AUTH_TOKEN
        deck_server.RFDB = db_path
        deck_server.AUTH_TOKEN = "pw-etag-token"
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.add_init_script(
                    """
                    window.WebSocket = function() {
                        this.readyState = 1;
                        this.close = function() {};
                        this.send = function() {};
                    };
                    """
                )

                req_log = []

                def on_response(resp):
                    if "/api/" in resp.url:
                        req_log.append({
                            "path": resp.url.split(f":{port}", 1)[-1],
                            "status": resp.status,
                            "inm": resp.request.headers.get("if-none-match"),
                            "etag": resp.headers.get("etag"),
                        })

                page.route("**/api/acks*", lambda route: route.abort())
                page.route("**/api/stage2*", lambda route: route.abort())
                page.on("response", on_response)

                page.goto(f"http://127.0.0.1:{port}/?boot=0&deck_token=pw-etag-token", wait_until="domcontentloaded")
                page.evaluate(
                    """
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    var auth = document.getElementById('deckAuthOverlay');
                    if (auth) auth.style.display = 'none';
                    M = { state: { lte: 'STANDBY', wifi: 'SCANNING', lte_cells: [] }, wifi: [], watchdog: { alerts: [] } };
                    if (typeof fetchACKS === 'function') fetchACKS = function() {};
                    if (typeof fetchINS === 'function') fetchINS = function() {};
                    if (typeof fetchHist === 'function') fetchHist = function() {};
                    if (typeof poll === 'function') poll = function() {};
                    window._cnt = { render: 0, drawDW: 0 };
                    var _origRender = render;
                    render = function() { window._cnt.render++; return _origRender.apply(this, arguments); };
                    var _origDW = drawDW;
                    drawDW = function() { window._cnt.drawDW++; return _origDW.apply(this, arguments); };
                    """
                )

                # Prime /api/meta, /api/hists, and /api/contact ETags via initial 200s
                page.evaluate(
                    """
                    openDrawer('w:aa:bb:cc:dd:ee:01');
                    fm();
                    """
                )
                page.wait_for_timeout(800)

                contact_path = "/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01"
                before = page.evaluate(
                    "({ cnt: Object.assign({}, window._cnt), note: $('dwN').value, body: $('dwB').innerHTML })"
                )
                self.assertEqual(before["note"], "initial note")
                self.assertIn("-54 dBm", before["body"])

                # 1. Both /api/meta and /api/contact unchanged -> fm() triggers conditional contact fetch, both 304, zero redraws
                req_log.clear()
                page.evaluate("fm();")
                page.wait_for_timeout(600)

                after_304 = page.evaluate("({ cnt: Object.assign({}, window._cnt), note: $('dwN').value })")
                meta_304 = [r for r in req_log if r["path"] == "/api/meta"]
                hists_304 = [r for r in req_log if r["path"] == "/api/hists"]
                contact_304 = [r for r in req_log if r["path"] == contact_path]
                self.assertTrue(meta_304, f"Expected /api/meta request, got {req_log}")
                self.assertEqual(meta_304[-1]["status"], 304)
                self.assertTrue(meta_304[-1]["inm"])
                self.assertTrue(hists_304, f"Expected /api/hists request, got {req_log}")
                self.assertEqual(hists_304[-1]["status"], 304)
                self.assertTrue(contact_304, f"Expected /api/contact refresh on /api/meta 304, got {req_log}")
                self.assertEqual(contact_304[-1]["status"], 304)
                self.assertTrue(contact_304[-1]["inm"])
                self.assertEqual(after_304["cnt"]["drawDW"], before["cnt"]["drawDW"])
                self.assertEqual(after_304["cnt"]["render"], before["cnt"]["render"])

                # 2. Mutate contact note & wifi RSSI while /api/meta and /api/hists remain unchanged -> /api/meta 304, /api/contact 200
                act_res = deck_server.do_action(
                    {"action": "note_set", "key": "w:aa:bb:cc:dd:ee:01", "txt": "updated via meta 304"},
                    auth_token="pw-etag-token",
                )
                self.assertTrue(act_res.get("ok"))
                conn = sqlite3.connect(db_path)
                conn.execute("UPDATE wifi SET rssi = -43 WHERE bssid = 'aa:bb:cc:dd:ee:01'")
                conn.commit()
                conn.close()

                req_log.clear()
                page.evaluate("fm();")
                page.wait_for_timeout(600)

                after_200 = page.evaluate(
                    "({ cnt: Object.assign({}, window._cnt), note: $('dwN').value, body: $('dwB').innerHTML })"
                )
                meta_2 = [r for r in req_log if r["path"] == "/api/meta"]
                hists_2 = [r for r in req_log if r["path"] == "/api/hists"]
                contact_2 = [r for r in req_log if r["path"] == contact_path]
                self.assertTrue(meta_2, f"Expected /api/meta request, got {req_log}")
                self.assertEqual(meta_2[-1]["status"], 304)
                self.assertTrue(hists_2, f"Expected /api/hists request, got {req_log}")
                self.assertEqual(hists_2[-1]["status"], 304)
                self.assertTrue(contact_2, f"Expected /api/contact request on /api/meta 304, got {req_log}")
                self.assertEqual(contact_2[-1]["status"], 200)
                self.assertEqual(after_200["note"], "updated via meta 304")
                self.assertIn("-43 dBm", after_200["body"])
                self.assertEqual(after_200["cnt"]["drawDW"], after_304["cnt"]["drawDW"] + 1)
                self.assertEqual(after_200["cnt"]["render"], after_304["cnt"]["render"])

                self.assertEqual(page_errors, [])
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.RFDB = orig_rfdb
            deck_server.AUTH_TOKEN = orig_tok
            deck_server.invalidate_field_cache()
            deck_server.invalidate_graph_snapshot_cache()
            shutil.rmtree(tmpdir, ignore_errors=True)

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_fetch_json_etag_poll_and_tmset_short_circuit_304(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pw_s2tm_")
        db_path = os.path.join(tmpdir, "rf.db")
        _init_graph_wal_db(db_path)
        orig_rfdb = deck_server.RFDB
        orig_tok = deck_server.AUTH_TOKEN
        deck_server.RFDB = db_path
        deck_server.AUTH_TOKEN = "pw-s2tm-token"
        deck_server.invalidate_s2_cache()
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.add_init_script(
                    """
                    window.WebSocket = function() {
                        this.readyState = 1;
                        this.close = function() {};
                        this.send = function() {};
                    };
                    """
                )

                req_log = []

                def on_response(resp):
                    if "/api/" in resp.url:
                        req_log.append({
                            "path": resp.url.split(f":{port}", 1)[-1],
                            "status": resp.status,
                            "inm": resp.request.headers.get("if-none-match"),
                            "etag": resp.headers.get("etag"),
                        })

                page.route("**/api/acks*", lambda route: route.abort())
                page.on("response", on_response)

                page.goto(f"http://127.0.0.1:{port}/?boot=0&deck_token=pw-s2tm-token", wait_until="domcontentloaded")
                page.evaluate(
                    """
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    var auth = document.getElementById('deckAuthOverlay');
                    if (auth) auth.style.display = 'none';
                    if (typeof fetchACKS === 'function') fetchACKS = function() {};
                    if (typeof fetchINS === 'function') fetchINS = function() {};
                    if (typeof fetchHist === 'function') fetchHist = function() {};
                    _wsPaused = false;
                    window._cnt = { render: 0, saveCache: 0 };
                    var _origRender = render;
                    render = function() { window._cnt.render++; return _origRender.apply(this, arguments); };
                    var _origSave = saveCache;
                    saveCache = function() { window._cnt.saveCache++; return _origSave.apply(this, arguments); };
                    """
                )

                # 1. fetchJsonEtag() returns 200 then 304 without parsing JSON
                fje = page.evaluate(
                    """
                    (function() {
                        _API_ETAGS = {};
                        _API_ETAG_N = 0;
                        return fetchJsonEtag('/api/meta').then(function(r1) {
                            return fetchJsonEtag('/api/meta').then(function(r2) {
                                return { r1: r1, r2: r2 };
                            });
                        });
                    })()
                    """
                )
                self.assertEqual(fje["r1"]["status"], 200)
                self.assertFalse(fje["r1"]["notModified"])
                self.assertIsInstance(fje["r1"]["data"], dict)
                self.assertEqual(fje["r2"]["status"], 304)
                self.assertTrue(fje["r2"]["notModified"])
                self.assertIsNone(fje["r2"]["data"])

                # 2. poll() cold 200 -> warm 304 with zero render() / saveCache()
                req_log.clear()
                page.evaluate("IS_CACHED = false; _pollSig = null; poll();")
                page.wait_for_timeout(500)
                s2_cold = [r for r in req_log if r["path"] == "/api/stage2"]
                self.assertTrue(s2_cold, f"Expected initial /api/stage2 poll, got {req_log}")
                self.assertEqual(s2_cold[-1]["status"], 200)
                self.assertTrue(s2_cold[-1]["etag"])

                before_poll = page.evaluate("({ cnt: Object.assign({}, window._cnt) })")
                req_log.clear()
                page.evaluate("poll();")
                page.wait_for_timeout(500)
                s2_warm = [r for r in req_log if r["path"] == "/api/stage2"]
                self.assertTrue(s2_warm, f"Expected warm /api/stage2 poll, got {req_log}")
                self.assertEqual(s2_warm[-1]["status"], 304)
                self.assertTrue(s2_warm[-1]["inm"])
                after_poll = page.evaluate("({ cnt: Object.assign({}, window._cnt) })")
                self.assertEqual(after_poll["cnt"]["render"], before_poll["cnt"]["render"])
                self.assertEqual(after_poll["cnt"]["saveCache"], before_poll["cnt"]["saveCache"])

                # 3. tmSet(30) after fm('graph') sends If-None-Match on /api/hists?mins=1440 and reuses HISTS on 304
                page.evaluate("fm('graph');")
                page.wait_for_timeout(500)
                req_log.clear()
                page.evaluate("tmSet(30);")
                page.wait_for_timeout(500)
                tm_reqs = [r for r in req_log if r["path"] == "/api/hists?mins=1440"]
                self.assertTrue(tm_reqs, f"Expected /api/hists?mins=1440 from tmSet, got {req_log}")
                self.assertEqual(tm_reqs[-1]["status"], 304)
                self.assertTrue(tm_reqs[-1]["inm"])
                tm_state = page.evaluate("({ deep: TM.deep, hasTmHists: !!(TM_HISTS && Object.keys(TM_HISTS).length > 0) })")
                self.assertTrue(tm_state["deep"])
                self.assertTrue(tm_state["hasTmHists"])

                self.assertEqual(page_errors, [])
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.RFDB = orig_rfdb
            deck_server.AUTH_TOKEN = orig_tok
            deck_server.invalidate_s2_cache()
            deck_server.invalidate_field_cache()
            deck_server.invalidate_graph_snapshot_cache()
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
