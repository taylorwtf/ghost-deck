#!/usr/bin/env python3
"""Tests for stale-while-revalidate snapshot cache, single-pass JSON hashing, and SQLite connection lifecycle."""

import json
import os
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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_full_wal_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")

    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "TestAP", 6, 2437, -58, "WPA2", "TestVendor", now - 600, now - 5),
    )
    conn.execute(
        "INSERT INTO cells VALUES (?,?,?)",
        (now - 10, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100, "mib": {"dl_bw": 10}}])),
    )
    conn.execute(
        "INSERT INTO sib1 VALUES (?,?,?)",
        (now - 10, 101, json.dumps({"cell_id": 98765, "tac": 42, "mcc": 310, "mnc": 260})),
    )
    conn.execute("INSERT INTO gnss VALUES (?,?,?,?,?,?)", (now - 10, 37.77, -122.42, 15.0, 9, 32.5))
    conn.execute("INSERT INTO phy VALUES (?,?)", (now - 10, -64))
    conn.execute("INSERT INTO mib VALUES (?,?)", (now - 10, json.dumps({"dl_bw": 10})))
    conn.execute("INSERT INTO paging VALUES (?,?)", (now - 10, "{}"))
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?)",
        (now - 10, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:01"),
    )
    for i in range(6):
        conn.execute(
            "INSERT INTO rssi_hist VALUES (?,?,?)",
            (now - 300 + i * 30, "w:aa:bb:cc:dd:ee:01", -60 + i),
        )
    conn.execute("INSERT INTO notes VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", "Office AP"))
    conn.execute("INSERT INTO watch VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", now - 100))
    conn.execute(
        "INSERT INTO ring_manifest VALUES (?,?,?,?)",
        ("seg_0001.pcap", 4096, "deadbeef" * 8, now - 10),
    )
    conn.commit()
    conn.close()


class _TrackedConn:
    def __init__(self, inner, on_close, fail_execute=False):
        self._inner = inner
        self._on_close = on_close
        self._fail_execute = fail_execute
        self._closed = False

    def execute(self, *args, **kwargs):
        if self._fail_execute:
            raise sqlite3.OperationalError("simulated query failure")
        return self._inner.execute(*args, **kwargs)

    def commit(self):
        return self._inner.commit()

    def close(self):
        if not self._closed:
            self._closed = True
            self._on_close()
        return self._inner.close()


class TestSWRSnapshotCacheAndSQLite(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_swr_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_full_wal_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)

        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB", "wifi": "LIVE", "lte_cells": []}, fh)
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        self.token = "swr-test-token-0123456789abcdef01234567"

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "RING_MANIFEST": deck_server.RING_MANIFEST,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "S2_CACHE_MAX_STALE": deck_server.S2_CACHE_MAX_STALE,
            "s2_db": deck_server.s2_db,
            "wr_db": deck_server.wr_db,
            "s2_bundle": deck_server.s2_bundle,
            "evt": deck_server.evt,
        }

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.RING_MANIFEST = os.path.join(self.tmpdir, "nonexistent_ring_manifest.jsonl")
        deck_server.AUTH_TOKEN = self.token
        deck_server.evt = lambda *args, **kwargs: None
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_warm_stale_callers_return_under_5ms_without_blocking_on_50ms_refresh(self):
        deck_server.S2_CACHE_TTL = 0.02
        build_count = 0
        build_lock = threading.Lock()
        lock_held_during_build = []
        refresh_started = threading.Event()
        refresh_done = threading.Event()

        def slow_s2_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
                n = build_count
            # Verify _S2_CACHE_LOCK is NOT held while s2_bundle() executes
            acquired = deck_server._S2_CACHE_LOCK.acquire(blocking=False)
            lock_held_during_build.append(not acquired)
            if acquired:
                deck_server._S2_CACHE_LOCK.release()
            if n >= 2:
                refresh_started.set()
                time.sleep(0.05)
                refresh_done.set()
            return {"ts": time.time(), "seq": n, "wifi": [], "cells_n": n}

        deck_server.s2_bundle = slow_s2_bundle

        # Cold build populates the cache with seq=1
        warm_payload, warm_hash = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(warm_payload.decode("utf-8"))["seq"], 1)
        self.assertEqual(build_count, 1)

        # Wait past TTL and mutate an input so cache is warm, stale, and dirty
        time.sleep(0.03)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB", "wifi": "LIVE", "lte_cells": [], "rev": 2}, fh)

        # Launch 6 concurrent callers on the warm stale cache
        barrier = threading.Barrier(6)
        latencies_ms = [None] * 6
        results = [None] * 6
        errors = []

        def caller(idx):
            try:
                barrier.wait(timeout=2.0)
                t0 = time.perf_counter()
                res = deck_server.get_s2_snapshot()
                latencies_ms[idx] = (time.perf_counter() - t0) * 1000.0
                results[idx] = res
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=caller, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=2.0)

        self.assertEqual(errors, [])
        for idx, lat in enumerate(latencies_ms):
            self.assertIsNotNone(lat)
            self.assertLess(
                lat,
                5.0,
                f"Caller {idx} waited {lat:.2f}ms on warm stale cache (expected < 5ms)",
            )
            self.assertEqual(results[idx], (warm_payload, warm_hash))

        # Additional stale calls while 50ms refresh is still in-flight must not spawn extra threads
        self.assertTrue(refresh_started.wait(timeout=1.0))
        extra_payload, extra_hash = deck_server.get_s2_snapshot()
        self.assertEqual((extra_payload, extra_hash), (warm_payload, warm_hash))

        # Wait for background refresh to complete and swap cache
        self.assertTrue(refresh_done.wait(timeout=2.0))
        deadline = time.monotonic() + 1.0
        refreshed_seq = 1
        while time.monotonic() < deadline:
            payload, _ = deck_server.get_s2_snapshot()
            refreshed_seq = json.loads(payload.decode("utf-8"))["seq"]
            if refreshed_seq == 2:
                break
            time.sleep(0.005)

        self.assertEqual(refreshed_seq, 2)
        self.assertEqual(build_count, 2, "Expected exactly 1 background refresh worker")
        self.assertEqual(lock_held_during_build, [False, False])

    def test_invalidate_s2_cache_prevents_stale_inflight_refresh_from_repopulating(self):
        deck_server.S2_CACHE_TTL = 0.01
        refresh_started = threading.Event()
        allow_refresh_finish = threading.Event()
        call_num = 0

        def controlled_bundle():
            nonlocal call_num
            call_num += 1
            n = call_num
            if n == 2:
                refresh_started.set()
                allow_refresh_finish.wait(timeout=2.0)
            return {"ts": time.time(), "seq": n}

        deck_server.s2_bundle = controlled_bundle

        p1, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p1)["seq"], 1)

        time.sleep(0.02)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB", "wifi": "LIVE", "lte_cells": [], "rev": 2}, fh)
        # Triggers background refresh #2, returns stale #1
        p_stale, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p_stale)["seq"], 1)
        self.assertTrue(refresh_started.wait(timeout=1.0))

        # Invalidate while refresh #2 is still in flight
        deck_server.invalidate_s2_cache()
        allow_refresh_finish.set()
        time.sleep(0.03)

        # Next call must NOT see stale refresh #2; it must perform cold build #3
        p3, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p3)["seq"], 3)

    def test_single_pass_json_dumps_and_ts_independent_content_hash(self):
        orig_dumps = deck_server.json.dumps
        dumps_calls = 0

        def counted_dumps(*args, **kwargs):
            nonlocal dumps_calls
            dumps_calls += 1
            return orig_dumps(*args, **kwargs)

        ts_values = iter([1700000001.25, 1700000099.75, 1700000200.5])
        payload_variants = iter([
            {"wifi": [{"bssid": "aa:bb:cc:dd:ee:01", "rssi": -58}], "cells_n": 1},
            {"wifi": [{"bssid": "aa:bb:cc:dd:ee:01", "rssi": -58}], "cells_n": 1},
            {"wifi": [{"bssid": "aa:bb:cc:dd:ee:01", "rssi": -42}], "cells_n": 2},
        ])

        def fake_bundle():
            data = dict(next(payload_variants))
            data["ts"] = next(ts_values)
            return data

        deck_server.s2_bundle = fake_bundle
        deck_server.json.dumps = counted_dumps
        try:
            payload1, hash1 = deck_server.get_s2_snapshot()
            self.assertEqual(dumps_calls, 1, "Expected exactly 1 json.dumps() call on first refresh")
            parsed1 = json.loads(payload1.decode("utf-8"))
            self.assertEqual(parsed1["ts"], 1700000001.25)
            self.assertEqual(parsed1["cells_n"], 1)

            # Force a second refresh where only "ts" changes
            deck_server.invalidate_s2_cache()
            payload2, hash2 = deck_server.get_s2_snapshot()
            self.assertEqual(dumps_calls, 2, "Expected exactly 1 json.dumps() call on second refresh")
            parsed2 = json.loads(payload2.decode("utf-8"))
            self.assertEqual(parsed2["ts"], 1700000099.75)
            self.assertEqual(hash1, hash2, "content_hash must remain stable when only ts changes")

            # Force a third refresh where payload content changes
            deck_server.invalidate_s2_cache()
            payload3, hash3 = deck_server.get_s2_snapshot()
            self.assertEqual(dumps_calls, 3, "Expected exactly 1 json.dumps() call on third refresh")
            parsed3 = json.loads(payload3.decode("utf-8"))
            self.assertEqual(parsed3["ts"], 1700000200.5)
            self.assertNotEqual(hash1, hash3, "content_hash must change when non-ts fields change")

            # Edge cases: ts-only bundle and bundle without ts
            only_ts_bytes, _ = deck_server._serialize_s2_bundle({"ts": 12345.5})
            self.assertEqual(json.loads(only_ts_bytes.decode("utf-8")), {"ts": 12345.5})
            no_ts_bytes, _ = deck_server._serialize_s2_bundle({"a": 1})
            self.assertEqual(json.loads(no_ts_bytes.decode("utf-8")), {"a": 1})
        finally:
            deck_server.json.dumps = orig_dumps

    def test_all_sqlite_handlers_close_connections_on_success_and_error_and_allow_wal_truncate(self):
        orig_s2_db = deck_server.s2_db
        orig_wr_db = deck_server.wr_db
        opens = 0
        closes = 0
        fail_execute = False

        def on_close():
            nonlocal closes
            closes += 1

        def tracked_s2_db():
            nonlocal opens
            opens += 1
            return _TrackedConn(orig_s2_db(), on_close, fail_execute=fail_execute)

        def tracked_wr_db():
            nonlocal opens
            opens += 1
            return _TrackedConn(orig_wr_db(), on_close, fail_execute=fail_execute)

        deck_server.s2_db = tracked_s2_db
        deck_server.wr_db = tracked_wr_db

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        def http_get(path):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as err:
                body = err.read()
                err.close()
                return err.code, body

        try:
            fd_dir = "/proc/self/fd"
            # Warm up once before measuring FDs
            deck_server.vault()
            self.assertEqual(opens, closes)

            fds_before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None

            direct_handlers = [
                ("vault", lambda: deck_server.vault(10)),
                ("field_prov", lambda: deck_server.field_prov()),
                ("heat", lambda: deck_server.heat(6, 300)),
                ("atlas", lambda: deck_server.atlas(10)),
                ("lte_truth", lambda: deck_server.lte_truth(24)),
                ("watch_add", lambda: deck_server.do_action({"action": "watch_add", "key": "w:11:22:33:44:55:66"}, auth_token=self.token)),
                ("watch_del", lambda: deck_server.do_action({"action": "watch_del", "key": "w:11:22:33:44:55:66"}, auth_token=self.token)),
                ("note_set", lambda: deck_server.do_action({"action": "note_set", "key": "w:aa:bb:cc:dd:ee:01", "txt": "Lab AP"}, auth_token=self.token)),
                ("export", lambda: deck_server.do_action({"action": "export"}, auth_token=self.token)),
                ("wifi_rows", lambda: deck_server.wifi_rows(10)),
                ("hist_bundle", lambda: deck_server.hist_bundle()),
                ("s2_bundle", lambda: deck_server.s2_bundle()),
                ("csv_export", lambda: deck_server.csv_export("wifi")),
                ("geojson_export", lambda: deck_server.geojson_export()),
                ("insights_bundle", lambda: deck_server.insights_bundle()),
                ("field_bundle", lambda: deck_server.field_bundle()),
            ]

            http_handlers = [
                ("contact_api", "/api/contact?key=w:aa:bb:cc:dd:ee:01"),
                ("hists_api", "/api/hists?mins=60"),
                ("meta_api", "/api/meta"),
            ]

            # 1. Success path for every handler
            fail_execute = False
            for name, fn in direct_handlers:
                before_opens = opens
                fn()
                self.assertGreater(opens, before_opens, f"{name} did not open a DB connection")
                self.assertEqual(opens, closes, f"{name} leaked DB connection on success")

            for name, path in http_handlers:
                before_opens = opens
                status, _ = http_get(path)
                self.assertEqual(status, 200, f"{name} returned {status}")
                self.assertGreater(opens, before_opens, f"{name} did not open a DB connection")
                self.assertEqual(opens, closes, f"{name} leaked DB connection on success")

            # 2. Query error path for every handler
            fail_execute = True
            for name, fn in direct_handlers:
                before_opens = opens
                try:
                    fn()
                except Exception:
                    pass
                self.assertGreater(opens, before_opens, f"{name} did not open a DB connection on error path")
                self.assertEqual(opens, closes, f"{name} leaked DB connection on query error")

            for name, path in http_handlers:
                before_opens = opens
                try:
                    http_get(path)
                except Exception:
                    pass
                self.assertGreater(opens, before_opens, f"{name} did not open a DB connection on error path")
                self.assertEqual(opens, closes, f"{name} leaked DB connection on query error")

            # 3. Verify zero FD leaks
            fds_after = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None
            if fds_before is not None and fds_after is not None:
                self.assertEqual(fds_after, fds_before, "SQLite handlers leaked file descriptors")

            # 4. Generate WAL traffic with persistent writer (matching rf_collector.py),
            # run readers, then verify PRAGMA wal_checkpoint(TRUNCATE) reclaims WAL to 0 bytes
            fail_execute = False
            writer = sqlite3.connect(self.db_path)
            try:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                now = time.time()
                for i in range(200):
                    writer.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (now + i, "w:aa:bb:cc:dd:ee:01", -55))
                writer.commit()

                wal_path = self.db_path + "-wal"
                self.assertTrue(os.path.exists(wal_path))
                self.assertGreater(os.path.getsize(wal_path), 0, "Expected non-empty WAL before checkpoint")

                # Read via handlers; none may hold open read transactions afterward
                deck_server.heat()
                deck_server.hist_bundle()
                deck_server.field_bundle()
                deck_server.insights_bundle()
                status, _ = http_get("/api/meta")
                self.assertEqual(status, 200)
                self.assertEqual(opens, closes)

                busy, log_frames, checkpointed = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(busy, 0, f"WAL checkpoint blocked (busy={busy})")
                self.assertEqual(log_frames, checkpointed)
                wal_size = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0
                self.assertEqual(wal_size, 0, f"Expected WAL to truncate to 0 bytes, got {wal_size}")
            finally:
                writer.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_pres_sqlite_handlers_return_503_on_operational_error_and_500_on_unexpected_error(self):
        orig_s2_db = deck_server.s2_db
        opens = 0
        closes = 0
        exc_to_raise = [None]

        class _ErrConn:
            def __init__(self, inner):
                self._inner = inner
                self._closed = False

            def execute(self, *args, **kwargs):
                if exc_to_raise[0] is not None:
                    raise exc_to_raise[0]
                return self._inner.execute(*args, **kwargs)

            def close(self):
                nonlocal closes
                if not self._closed:
                    self._closed = True
                    closes += 1
                return self._inner.close()

        def tracked_s2_db():
            nonlocal opens
            opens += 1
            return _ErrConn(orig_s2_db())

        deck_server.s2_db = tracked_s2_db

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        def http_get(path):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8")
                err.close()
                return err.code, json.loads(body)

        endpoints = [
            "/api/contact?key=w:aa:bb:cc:dd:ee:01",
            "/api/hists?mins=60",
            "/api/meta",
        ]

        try:
            # 1. sqlite3.OperationalError -> HTTP 503 structured JSON, no path leakage
            exc_to_raise[0] = sqlite3.OperationalError("database is locked: /data/adb/rf.db")
            for path in endpoints:
                before_opens = opens
                status, payload = http_get(path)
                self.assertEqual(status, 503, f"Expected 503 on {path}, got {status}: {payload}")
                self.assertEqual(payload, {"error": "database unavailable"})
                self.assertNotIn("/data/adb/rf.db", json.dumps(payload))
                self.assertGreater(opens, before_opens)
                self.assertEqual(opens, closes, f"{path} leaked SQLite connection on 503")

            # 2. Unexpected Exception -> HTTP 500 structured JSON, no internal leakage
            exc_to_raise[0] = RuntimeError("unexpected failure at /internal/secret")
            for path in endpoints:
                before_opens = opens
                status, payload = http_get(path)
                self.assertEqual(status, 500, f"Expected 500 on {path}, got {status}: {payload}")
                self.assertEqual(payload, {"error": "internal server error"})
                self.assertNotIn("/internal/secret", json.dumps(payload))
                self.assertGreater(opens, before_opens)
                self.assertEqual(opens, closes, f"{path} leaked SQLite connection on 500")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_s2_cache_expires_after_max_stale_on_refresh_failure_and_recovers(self):
        deck_server.S2_CACHE_TTL = 0.02
        deck_server.S2_CACHE_MAX_STALE = 0.09
        mode = {"fail": False, "seq": 0}
        bg_failed = threading.Event()

        def controlled_bundle():
            if mode["fail"]:
                bg_failed.set()
                raise sqlite3.OperationalError("simulated s2 db lock")
            mode["seq"] += 1
            return {"ts": time.time(), "seq": mode["seq"]}

        deck_server.s2_bundle = controlled_bundle

        # Cold build succeeds with seq=1
        p1, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p1)["seq"], 1)
        self.assertIsNone(deck_server._S2_CACHE["last_refresh_error"])

        # Mutate source input and make subsequent builds fail
        mode["fail"] = True
        time.sleep(0.03)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB", "wifi": "LIVE", "lte_cells": [], "rev": 2}, fh)

        # Within S2_CACHE_MAX_STALE, serves stale seq=1 and kicks off failing background refresh
        p_stale, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p_stale)["seq"], 1)
        self.assertTrue(bg_failed.wait(timeout=1.0))

        # Wait for background refresh error to be recorded
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and deck_server._S2_CACHE["last_refresh_error"] is None:
            time.sleep(0.005)
        self.assertIsNotNone(deck_server._S2_CACHE["last_refresh_error"])
        self.assertIn("simulated s2 db lock", deck_server._S2_CACHE["last_refresh_error"])

        # Once age exceeds S2_CACHE_MAX_STALE, must stop serving stale bytes and surface error
        time.sleep(0.08)
        with self.assertRaises(sqlite3.OperationalError):
            deck_server.get_s2_snapshot()
        self.assertIsNotNone(deck_server._S2_CACHE["last_refresh_error"])

        # Once backend recovers, foreground rebuild succeeds and clears last_refresh_error
        mode["fail"] = False
        p2, _ = deck_server.get_s2_snapshot()
        self.assertEqual(json.loads(p2)["seq"], 2)
        self.assertIsNone(deck_server._S2_CACHE["last_refresh_error"])

    def test_heartbeat_loop_closes_socket_on_connect_error_and_success(self):
        import socket as socket_mod
        from unittest import mock

        class _StopLoop(BaseException):
            pass

        created = []
        connect_behaviors = iter([
            OSError("connection refused"),
            socket_mod.timeout("timed out"),
            None,
        ])
        observed_states = []

        class _FakeSocket:
            def __init__(self):
                self.timeout = None
                self.closed = False
                self.connected_to = None
                created.append(self)

            def settimeout(self, t):
                self.timeout = t

            def connect(self, target):
                self.connected_to = target
                outcome = next(connect_behaviors)
                if outcome is not None:
                    raise outcome

            def close(self):
                self.closed = True

        def fake_sleep(_secs):
            with deck_server.LOCK:
                observed_states.append((deck_server.STATE.get("hb_ok"), deck_server.STATE.get("hb_ms")))
            if len(observed_states) >= 3:
                raise _StopLoop()

        orig_hb_ok = deck_server.STATE.get("hb_ok")
        orig_hb_ms = deck_server.STATE.get("hb_ms")
        try:
            with mock.patch("socket.socket", side_effect=_FakeSocket), mock.patch.object(
                deck_server.time, "sleep", side_effect=fake_sleep
            ):
                with self.assertRaises(_StopLoop):
                    deck_server.heartbeat_loop()
        finally:
            with deck_server.LOCK:
                deck_server.STATE["hb_ok"] = orig_hb_ok
                deck_server.STATE["hb_ms"] = orig_hb_ms

        self.assertEqual(len(created), 3)
        for idx, sock in enumerate(created):
            self.assertEqual(sock.timeout, 2)
            self.assertTrue(sock.closed, f"Socket #{idx} leaked (not closed)")

        self.assertEqual(observed_states[0], (False, None))
        self.assertEqual(observed_states[1], (False, None))
        self.assertTrue(observed_states[2][0])
        self.assertIsInstance(observed_states[2][1], float)
        self.assertGreaterEqual(observed_states[2][1], 0.0)


if __name__ == "__main__":
    unittest.main()
