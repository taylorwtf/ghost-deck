#!/usr/bin/env python3
"""Regression tests for indexed queries in /api/contact and /api/meta."""

import datetime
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
import rfdb_fleet  # noqa: E402


def _init_fleet_db(db_path, with_rssi_hist_keys=True, populate_trigger=True):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE wifi (
            bssid TEXT,
            ssid TEXT,
            chan INTEGER,
            mhz INTEGER,
            rssi INTEGER,
            cipher TEXT,
            vendor TEXT,
            first REAL,
            last REAL,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v',
            PRIMARY KEY (node_id, bssid)
        );
        CREATE TABLE rssi_hist (
            key TEXT,
            ts REAL,
            v REAL,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX idx_wifi_last ON wifi(last);
        """
    )
    if with_rssi_hist_keys:
        conn.execute(rfdb_fleet.RSSI_HIST_KEYS_DDL)
        for ddl in rfdb_fleet.RSSI_HIST_KEYS_INDEX_DDLS:
            conn.execute(ddl)
        if populate_trigger:
            conn.execute(rfdb_fleet.RSSI_HIST_KEYS_TRIGGER_DDL)
    conn.commit()
    return conn


def _ref_active_days_7d(timestamps, now_ts):
    now_lt = time.localtime(now_ts)
    today = datetime.date(now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday)
    start_day = today - datetime.timedelta(days=6)
    end_day = today + datetime.timedelta(days=1)
    lo = time.mktime((start_day.year, start_day.month, start_day.day, 0, 0, 0, 0, 0, -1))
    hi = time.mktime((end_day.year, end_day.month, end_day.day, 0, 0, 0, 0, 0, -1))
    return len({time.strftime("%Y%m%d", time.localtime(ts)) for ts in timestamps if lo <= ts < hi})


class TestContactAndMetaIndexedQueries(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_idx_meta_contact_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_fleet_db(self.db_path).close()

        self.token = "test-indexed-contact-meta-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        with deck_server._HIST_ROWS_CACHE_LOCK:
            deck_server._HIST_ROWS_CACHE.clear()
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
        with deck_server._HIST_ROWS_CACHE_LOCK:
            deck_server._HIST_ROWS_CACHE.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_active_days_7d_uses_index_and_matches_localtime_across_dst(self):
        conn = sqlite3.connect(self.db_path)
        try:
            # Verify SQLite uses covering index idx_rssi_hist_key_ts for both probe forms.
            for sql in (
                "EXPLAIN QUERY PLAN SELECT EXISTS (SELECT 1 FROM rssi_hist WHERE key=? AND ts>? AND ts<?)",
                "EXPLAIN QUERY PLAN SELECT EXISTS (SELECT 1 FROM rssi_hist WHERE key=? AND ts>=? AND ts<?)",
            ):
                plan = " ".join(str(r) for r in conn.execute(sql, ("w:aa:01", 1000.0, 2000.0)).fetchall())
                self.assertIn("idx_rssi_hist_key_ts", plan)

            orig_tz = os.environ.get("TZ")
            try:
                os.environ["TZ"] = "America/Los_Angeles"
                if hasattr(time, "tzset"):
                    time.tzset()

                # 1) Spring-forward DST (2026-03-08 02:00 PST -> 03:00 PDT).
                # now = 2026-03-09 00:30:00 PDT => 7 local calendar days: 2026-03-03 through 2026-03-09.
                now_spring = time.mktime((2026, 3, 9, 0, 30, 0, 0, 0, -1))
                spring_windows = deck_server._local_day_windows_7d(now=now_spring)
                self.assertEqual(len(spring_windows), 7)
                self.assertTrue(all(strict_lo is False for _, _, strict_lo in spring_windows))
                start_spring = time.mktime((2026, 3, 3, 0, 0, 0, 0, 0, -1))
                spring_samples = [
                    start_spring - 1.0,  # 2026-03-02 23:59:59 PST (excluded)
                    start_spring,  # 2026-03-03 00:00:00 PST exact midnight (day 1)
                    time.mktime((2026, 3, 3, 23, 59, 59, 0, 0, -1)),  # duplicate day 1
                    time.mktime((2026, 3, 5, 12, 0, 0, 0, 0, -1)),  # day 2
                    time.mktime((2026, 3, 8, 1, 30, 0, 0, 0, -1)),  # DST day before jump (day 3)
                    time.mktime((2026, 3, 8, 3, 30, 0, 0, 0, -1)),  # DST day after jump (same day 3)
                    time.mktime((2026, 3, 9, 0, 15, 0, 0, 0, -1)),  # today (day 4)
                ]
                key_s = "w:aa:bb:cc:dd:ee:01"
                conn.executemany(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -60)",
                    [(key_s, ts) for ts in spring_samples],
                )
                conn.commit()
                self.assertEqual(
                    deck_server._count_active_days_7d(conn, key_s, now=now_spring),
                    _ref_active_days_7d(spring_samples, now_spring),
                )
                self.assertEqual(deck_server._count_active_days_7d(conn, key_s, now=now_spring), 4)

                # 2) Fall-back DST (2026-11-01 02:00 PDT -> 01:00 PST).
                # now = 2026-11-02 23:30:00 PST => 7 local calendar days: 2026-10-27 through 2026-11-02.
                now_fall = time.mktime((2026, 11, 2, 23, 30, 0, 0, 0, -1))
                fall_windows = deck_server._local_day_windows_7d(now=now_fall)
                self.assertEqual(len(fall_windows), 7)
                self.assertTrue(all(strict_lo is False for _, _, strict_lo in fall_windows))
                start_fall = time.mktime((2026, 10, 27, 0, 0, 0, 0, 0, -1))
                fall_samples = [
                    start_fall - 1.0,  # 2026-10-26 23:59:59 PDT (excluded)
                    start_fall,  # 2026-10-27 00:00:00 PDT exact midnight (day 1)
                    time.mktime((2026, 11, 1, 1, 30, 0, 0, 0, 1)),  # 1:30 PDT (day 2)
                    time.mktime((2026, 11, 1, 1, 30, 0, 0, 0, 0)),  # 1:30 PST (same day 2)
                    time.mktime((2026, 11, 2, 23, 29, 0, 0, 0, -1)),  # 2026-11-02 (day 3)
                ]
                key_f = "w:aa:bb:cc:dd:ee:02"
                conn.executemany(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -65)",
                    [(key_f, ts) for ts in fall_samples],
                )
                conn.commit()
                self.assertEqual(
                    deck_server._count_active_days_7d(conn, key_f, now=now_fall),
                    _ref_active_days_7d(fall_samples, now_fall),
                )
                self.assertEqual(deck_server._count_active_days_7d(conn, key_f, now=now_fall), 3)
            finally:
                if orig_tz is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = orig_tz
                if hasattr(time, "tzset"):
                    time.tzset()
        finally:
            conn.close()

    def test_active_days_7d_persistent_emitter_boundaries_and_rollovers(self):
        conn = sqlite3.connect(self.db_path)
        try:
            orig_tz = os.environ.get("TZ")
            try:
                os.environ["TZ"] = "America/Los_Angeles"
                if hasattr(time, "tzset"):
                    time.tzset()

                # Persistent emitter over 10 consecutive days across normal midday, DST, month, and year rollovers.
                cases = [
                    ("normal_midday", datetime.date(2026, 12, 31), 12),
                    ("spring_dst", datetime.date(2026, 3, 9), 12),
                    ("fall_dst", datetime.date(2026, 11, 2), 12),
                    ("month_rollover", datetime.date(2026, 3, 2), 12),
                    ("leap_month_rollover", datetime.date(2024, 3, 2), 12),
                    ("year_rollover", datetime.date(2027, 1, 2), 12),
                ]
                for idx, (label, today, hour) in enumerate(cases):
                    now_ts = time.mktime((today.year, today.month, today.day, hour, 0, 0, 0, 0, -1))
                    windows = deck_server._local_day_windows_7d(now=now_ts)
                    self.assertEqual(len(windows), 7, label)
                    self.assertTrue(all(strict_lo is False for _, _, strict_lo in windows), label)

                    key = f"w:aa:bb:cc:dd:10:{idx:02x}"
                    samples = []
                    for back in range(10):
                        day = today - datetime.timedelta(days=back)
                        samples.append(time.mktime((day.year, day.month, day.day, 0, 0, 0, 0, 0, -1)))
                        samples.append(time.mktime((day.year, day.month, day.day, 12, 0, 0, 0, 0, -1)))
                    conn.executemany(
                        "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -58)",
                        [(key, ts) for ts in samples],
                    )
                    conn.commit()
                    got = deck_server._count_active_days_7d(conn, key, now=now_ts)
                    self.assertEqual(got, 7, label)
                    self.assertEqual(got, _ref_active_days_7d(samples, now_ts), label)

                # Exact midnight boundary check: 1s before start midnight is excluded, exact start midnight is included,
                # and exact next-day midnight (today + 1) is excluded.
                today = datetime.date(2027, 1, 2)
                now_ts = time.mktime((today.year, today.month, today.day, 12, 0, 0, 0, 0, -1))
                start_day = today - datetime.timedelta(days=6)  # 2026-12-27
                next_day = today + datetime.timedelta(days=1)  # 2027-01-03
                start_mid = time.mktime((start_day.year, start_day.month, start_day.day, 0, 0, 0, 0, 0, -1))
                next_mid = time.mktime((next_day.year, next_day.month, next_day.day, 0, 0, 0, 0, 0, -1))

                key_before = "w:aa:bb:cc:dd:20:01"
                conn.executemany(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -62)",
                    [(key_before, start_mid - 1.0), (key_before, next_mid)],
                )
                key_exact = "w:aa:bb:cc:dd:20:02"
                conn.execute(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -62)",
                    (key_exact, start_mid),
                )
                conn.commit()
                self.assertEqual(deck_server._count_active_days_7d(conn, key_before, now=now_ts), 0)
                self.assertEqual(deck_server._count_active_days_7d(conn, key_exact, now=now_ts), 1)
            finally:
                if orig_tz is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = orig_tz
                if hasattr(time, "tzset"):
                    time.tzset()
        finally:
            conn.close()

    def test_contact_api_persistent_emitter_never_exceeds_7_active_days(self):
        now_ts = time.time()
        now_lt = time.localtime(now_ts)
        today = datetime.date(now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday)
        bssid = "aa:bb:cc:dd:ee:77"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid, "PERSIST-AP", 6, 2437, -50, "WPA2", "VendorP", now_ts - 10 * 86400, now_ts - 5, "node-a"),
            )
            rows = []
            for back in range(10):
                day = today - datetime.timedelta(days=back)
                ts = time.mktime((day.year, day.month, day.day, 0, 1, 0, 0, 0, -1))
                rows.append((f"w:{bssid}", ts, -52, "node-a"))
            conn.executemany(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        status, body = self._get(f"/api/contact?key=w:{bssid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["active_days_7d"], 7)

    def test_contact_api_multinode_wifi_returns_freshest_observation(self):
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:10"
        conn = sqlite3.connect(self.db_path)
        try:
            # Insert older row under node-a (sorts first by PK) and fresher row under node-z.
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid, "STALE-AP", 1, 2412, -85, "WPA2", "OldVendor", now - 600, now - 300, "node-a"),
            )
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid, "FRESH-AP", 36, 5180, -48, "WPA3", "NewVendor", now - 500, now - 5, "node-z"),
            )
            # Also insert a second BSSID with reverse PK order (fresher under node-a, older under node-z).
            bssid2 = "aa:bb:cc:dd:ee:11"
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid2, "FRESH-A", 6, 2437, -52, "WPA2", "VendorA", now - 400, now - 2, "node-a"),
            )
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid2, "STALE-Z", 11, 2462, -91, "WPA2", "VendorZ", now - 400, now - 200, "node-z"),
            )
            # Add rssi_hist rows across 3 distinct days for bssid.
            for day_offset in (0, 2, 5):
                conn.execute(
                    "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                    (f"w:{bssid}", now - day_offset * 86400 - 10, -55, "node-z"),
                )
            conn.commit()
        finally:
            conn.close()

        status, body = self._get(f"/api/contact?key=w:{bssid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["facts"]["ssid"], "FRESH-AP")
        self.assertEqual(body["facts"]["rssi"], -48)
        self.assertEqual(body["facts"]["mhz"], 5180)
        self.assertEqual(body["active_days_7d"], 3)

        status2, body2 = self._get(f"/api/contact?key=w:{bssid2}")
        self.assertEqual(status2, 200)
        self.assertEqual(body2["facts"]["ssid"], "FRESH-A")
        self.assertEqual(body2["facts"]["rssi"], -52)

    def test_meta_api_presence_1h_uses_rssi_hist_keys_and_falls_back_on_legacy_dbs(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            plan = " ".join(
                str(r)
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(DISTINCT key) FROM rssi_hist_keys WHERE last_ts > ?",
                    (now - 3600,),
                ).fetchall()
            )
            self.assertIn("idx_rssi_hist_keys_last_ts", plan)

            # Insert multi-node observations: same key on 2 nodes + 1 unique recent key + 1 stale key.
            rows = [
                ("w:11:11:11:11:11:01", now - 120, -60, "node-a"),
                ("w:11:11:11:11:11:01", now - 60, -58, "node-b"),
                ("w:11:11:11:11:11:02", now - 300, -70, "node-a"),
                ("w:11:11:11:11:11:03", now - 7200, -80, "node-a"),
            ]
            conn.executemany(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        status, meta = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["presence_1h"], 2)
        self.assertEqual(meta["hist_rows"], 4)

        # Populated rssi_hist_keys with 0 recent keys should NOT fall back to rssi_hist.
        stale_only_db = os.path.join(self.tmpdir, "stale_only.db")
        c_stale = _init_fleet_db(stale_only_db, with_rssi_hist_keys=True, populate_trigger=False)
        try:
            c_stale.execute(
                "INSERT INTO rssi_hist_keys (node_id, key, last_ts) VALUES ('node-a', 'w:old', ?)",
                (now - 7200,),
            )
            # Even if rssi_hist has a row, populated rssi_hist_keys is authoritative.
            c_stale.execute(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES ('w:untracked', ?, -55, 'node-a')",
                (now - 30,),
            )
            c_stale.commit()
            self.assertEqual(deck_server._query_presence_1h(c_stale, now - 3600), 0)
        finally:
            c_stale.close()

        # Legacy DB without rssi_hist_keys table falls back to rssi_hist.
        no_keys_db = os.path.join(self.tmpdir, "legacy_no_keys.db")
        c_legacy = _init_fleet_db(no_keys_db, with_rssi_hist_keys=False)
        try:
            c_legacy.executemany(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                [
                    ("w:22:22:22:22:22:01", now - 60, -61, "node-a"),
                    ("w:22:22:22:22:22:01", now - 30, -59, "node-b"),
                    ("w:22:22:22:22:22:02", now - 120, -68, "node-a"),
                    ("w:22:22:22:22:22:03", now - 5000, -75, "node-a"),
                ],
            )
            c_legacy.commit()
        finally:
            c_legacy.close()

        deck_server.RFDB = no_keys_db
        status, meta_legacy = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta_legacy["presence_1h"], 2)
        self.assertEqual(meta_legacy["hist_rows"], 4)

        # Legacy DB with empty rssi_hist_keys table but populated rssi_hist falls back to rssi_hist.
        empty_keys_db = os.path.join(self.tmpdir, "legacy_empty_keys.db")
        c_empty_keys = _init_fleet_db(empty_keys_db, with_rssi_hist_keys=True, populate_trigger=False)
        try:
            c_empty_keys.execute(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                ("w:33:33:33:33:33:01", now - 45, -62, "node-a"),
            )
            c_empty_keys.commit()
        finally:
            c_empty_keys.close()

        deck_server.RFDB = empty_keys_db
        status, meta_empty_keys = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta_empty_keys["presence_1h"], 1)
        self.assertEqual(meta_empty_keys["hist_rows"], 1)

    def test_meta_api_hist_rows_cache_ttl_and_rfdb_isolation(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES ('w:aa', ?, -60)", (now - 10,))
            conn.commit()
        finally:
            conn.close()

        # First call populates cache for self.db_path.
        status, meta1 = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta1["hist_rows"], 1)

        # Insert another row; within TTL, cached value is returned without re-scanning.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES ('w:bb', ?, -65)", (now - 5,))
            conn.commit()
        finally:
            conn.close()

        status, meta2 = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta2["hist_rows"], 1)

        # Switching RFDB to a different DB path is isolated from self.db_path's cached count.
        other_db = os.path.join(self.tmpdir, "other_rf.db")
        c_other = _init_fleet_db(other_db)
        try:
            c_other.executemany(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, -70)",
                [(f"w:cc:{i}", now - i) for i in range(5)],
            )
            c_other.commit()
        finally:
            c_other.close()

        deck_server.RFDB = other_db
        status, meta_other = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta_other["hist_rows"], 5)

        # Direct helper refresh when TTL=0 picks up the new row in self.db_path.
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(deck_server._get_hist_rows(conn, db_path=self.db_path, ttl=0.0), 2)
        finally:
            conn.close()

        # Replacing an already-cached DB path with an empty SQLite file returns empty HTTP 200 (not stale hist_rows).
        os.remove(other_db)
        sqlite3.connect(other_db).close()
        status, empty_body = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(empty_body, {"watch": [], "occ": {}, "presence_1h": 0, "hist_rows": 0})

    def test_meta_api_occ_filters_invalid_mhz_and_deduplicates_multinode_bssids(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            wifi_rows = [
                # Valid 2.4G seen by two nodes with mixed-case BSSID -> counts as 1
                ("AA:BB:CC:00:00:01", "AP-24-A", 6, 2437, -60, "WPA2", "V", now - 100, now - 10, "node-a"),
                ("aa:bb:cc:00:00:01", "AP-24-A", 6, 2437, -65, "WPA2", "V", now - 100, now - 5, "node-b"),
                # Second unique 2.4G AP (string mhz) -> counts as 2 total in 2.4G
                ("aa:bb:cc:00:00:02", "AP-24-B", 1, "2412", -70, "WPA2", "V", now - 100, now - 5, "node-a"),
                # SUB5 AP
                ("aa:bb:cc:00:00:03", "AP-SUB5", 0, 3550, -72, "WPA2", "V", now - 100, now - 5, "node-a"),
                # 5G AP seen by two nodes -> counts as 1
                ("aa:bb:cc:00:00:04", "AP-5G", 36, 5180, -55, "WPA3", "V", now - 100, now - 5, "node-a"),
                ("AA:BB:CC:00:00:04", "AP-5G", 36, "5180", -58, "WPA3", "V", now - 100, now - 3, "node-b"),
                # Invalid mhz values: NULL, 0, negative, empty string, non-numeric -> must NOT enter 2.4G
                ("aa:bb:cc:00:00:90", "UNK-NULL", 0, None, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:00:00:91", "UNK-ZERO", 0, 0, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:00:00:92", "UNK-NEG", 0, -2412, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:00:00:93", "UNK-EMPTY", 0, "", -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:00:00:94", "UNK-STR", 0, "unknown", -80, "WPA2", "V", now - 100, now - 5, "node-a"),
            ]
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                wifi_rows,
            )
            conn.commit()
        finally:
            conn.close()

        status, meta = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["occ"], {"2.4G": 2, "SUB5": 1, "5G": 1})

    def test_meta_api_occ_counts_channel_14_in_24g_and_2486_in_sub5(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            wifi_rows = [
                # Channel 14 (2484 MHz) and upper 2.4G cutoff (2485 MHz) -> 2.4G
                ("aa:bb:cc:14:00:01", "AP-CH14", 14, 2484, -62, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:02", "AP-2485", 14, 2485, -64, "WPA2", "V", now - 100, now - 5, "node-a"),
                # 2486 MHz through 4900 MHz -> SUB5
                ("aa:bb:cc:14:00:03", "AP-2486", 0, 2486, -68, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:04", "AP-4900", 0, 4900, -70, "WPA2", "V", now - 100, now - 5, "node-a"),
                # > 4900 MHz -> 5G
                ("aa:bb:cc:14:00:05", "AP-4901", 0, 4901, -58, "WPA3", "V", now - 100, now - 5, "node-a"),
                # Invalid mhz values remain excluded
                ("aa:bb:cc:14:00:90", "UNK-NULL", 0, None, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:91", "UNK-ZERO", 0, 0, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:92", "UNK-NEG", 0, -2484, -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:93", "UNK-EMPTY", 0, "", -80, "WPA2", "V", now - 100, now - 5, "node-a"),
                ("aa:bb:cc:14:00:94", "UNK-STR", 0, "unknown", -80, "WPA2", "V", now - 100, now - 5, "node-a"),
            ]
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                wifi_rows,
            )
            conn.commit()
        finally:
            conn.close()

        status, meta = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["occ"], {"2.4G": 2, "SUB5": 2, "5G": 1})


if __name__ == "__main__":
    unittest.main()
