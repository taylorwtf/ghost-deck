#!/usr/bin/env python3
"""Regression tests for PRIMARY KEY(key) enforcement and migration on watch and notes tables."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _create_legacy_unkeyed_db(db_path):
    """Create a database matching the old schema without PRIMARY KEY on watch/notes."""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
          cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
        CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
        CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
        CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
        CREATE TABLE watch(key TEXT,ts REAL);
        CREATE TABLE notes(key TEXT,txt TEXT);
        CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
        """
    )
    conn.commit()
    conn.close()


def _key_pk_flag(conn, table):
    for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if row[1] == "key":
            return row[5]
    return 0


class TestWatchNotesMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pk_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_collector_db = rf_collector.DB
        self._orig_server_rfdb = deck_server.RFDB
        rf_collector.DB = self.db_path
        deck_server.RFDB = self.db_path

    def tearDown(self):
        rf_collector.DB = self._orig_collector_db
        deck_server.RFDB = self._orig_server_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_fresh_db_init_defines_primary_keys(self):
        conn = rf_collector.db_init()
        try:
            self.assertGreater(_key_pk_flag(conn, "watch"), 0)
            self.assertGreater(_key_pk_flag(conn, "notes"), 0)

            conn.execute("INSERT OR REPLACE INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 100.0))
            conn.execute("INSERT OR REPLACE INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 200.0))
            conn.execute("INSERT OR REPLACE INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", "v1"))
            conn.execute("INSERT OR REPLACE INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", "v2"))
            conn.commit()

            self.assertEqual(
                conn.execute("SELECT key, ts FROM watch").fetchall(),
                [("w:aa:bb:cc:dd:ee:01", 200.0)],
            )
            self.assertEqual(
                conn.execute("SELECT key, txt FROM notes").fetchall(),
                [("w:aa:bb:cc:dd:ee:01", "v2")],
            )
        finally:
            conn.close()

    def test_legacy_migration_deduplicates_highest_rowid_excludes_null_and_is_idempotent(self):
        _create_legacy_unkeyed_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        # Insert duplicates where highest rowid has the newest write (even if value differs)
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 300.0))
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 150.0))  # highest rowid
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:02", 400.0))
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", (None, 999.0))

        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", "v1_old"))
        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", "v2_new"))  # highest rowid
        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:02", "single"))
        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", (None, "orphan_null"))
        conn.commit()
        self.assertEqual(_key_pk_flag(conn, "watch"), 0)
        self.assertEqual(_key_pk_flag(conn, "notes"), 0)
        conn.close()

        # First migration via db_init
        c1 = rf_collector.db_init()
        try:
            self.assertGreater(_key_pk_flag(c1, "watch"), 0)
            self.assertGreater(_key_pk_flag(c1, "notes"), 0)
            watch_rows = c1.execute("SELECT rowid, key, ts FROM watch ORDER BY key").fetchall()
            notes_rows = c1.execute("SELECT rowid, key, txt FROM notes ORDER BY key").fetchall()
            self.assertEqual(
                [(k, ts) for _, k, ts in watch_rows],
                [("w:aa:bb:cc:dd:ee:01", 150.0), ("w:aa:bb:cc:dd:ee:02", 400.0)],
            )
            self.assertEqual(
                [(k, txt) for _, k, txt in notes_rows],
                [("w:aa:bb:cc:dd:ee:01", "v2_new"), ("w:aa:bb:cc:dd:ee:02", "single")],
            )
        finally:
            c1.close()

        # Re-running migration must be an idempotent no-op
        c2 = rf_collector.db_init()
        try:
            self.assertEqual(
                c2.execute("SELECT rowid, key, ts FROM watch ORDER BY key").fetchall(),
                watch_rows,
            )
            self.assertEqual(
                c2.execute("SELECT rowid, key, txt FROM notes ORDER BY key").fetchall(),
                notes_rows,
            )
        finally:
            c2.close()

    def test_wr_db_migrates_unkeyed_db_before_collector_starts(self):
        _create_legacy_unkeyed_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:11:22:33:44:55:66", 10.0))
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:11:22:33:44:55:66", 20.0))
        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:11:22:33:44:55:66", "old"))
        conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:11:22:33:44:55:66", "new"))
        conn.commit()
        conn.close()

        wconn = deck_server.wr_db()
        try:
            self.assertGreater(_key_pk_flag(wconn, "watch"), 0)
            self.assertGreater(_key_pk_flag(wconn, "notes"), 0)
            self.assertEqual(
                wconn.execute("SELECT key, ts FROM watch").fetchall(),
                [("w:11:22:33:44:55:66", 20.0)],
            )
            self.assertEqual(
                wconn.execute("SELECT key, txt FROM notes").fetchall(),
                [("w:11:22:33:44:55:66", "new")],
            )
        finally:
            wconn.close()

    def test_wr_db_creates_keyed_tables_on_empty_db(self):
        wconn = deck_server.wr_db()
        try:
            self.assertGreater(_key_pk_flag(wconn, "watch"), 0)
            self.assertGreater(_key_pk_flag(wconn, "notes"), 0)
        finally:
            wconn.close()

    def test_concurrent_migration_serializes_cleanly(self):
        _create_legacy_unkeyed_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        for i in range(20):
            conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", float(i)))
            conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", f"note_{i}"))
        conn.commit()
        conn.close()

        barrier = threading.Barrier(4)
        errors = []

        def worker():
            try:
                barrier.wait()
                c = deck_server.wr_db()
                c.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)

        self.assertEqual(errors, [])
        check = sqlite3.connect(self.db_path)
        try:
            self.assertGreater(_key_pk_flag(check, "watch"), 0)
            self.assertGreater(_key_pk_flag(check, "notes"), 0)
            self.assertEqual(
                check.execute("SELECT key, ts FROM watch").fetchall(),
                [("w:aa:bb:cc:dd:ee:ff", 19.0)],
            )
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes").fetchall(),
                [("w:aa:bb:cc:dd:ee:ff", "note_19")],
            )
        finally:
            check.close()

    def test_migration_rolls_back_on_error(self):
        _create_legacy_unkeyed_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 10.0))
        conn.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:01", 20.0))
        conn.commit()

        class FailingConn:
            def __init__(self, inner):
                self._inner = inner

            @property
            def in_transaction(self):
                return self._inner.in_transaction

            def execute(self, sql, *args):
                if "DROP TABLE watch" in sql:
                    raise sqlite3.OperationalError("simulated failure")
                return self._inner.execute(sql, *args)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

        with self.assertRaises(sqlite3.OperationalError):
            rf_collector.ensure_watch_notes_pk(FailingConn(conn))

        # Transaction was rolled back: original rows and schema remain intact, temp table gone
        self.assertFalse(conn.in_transaction)
        self.assertEqual(_key_pk_flag(conn, "watch"), 0)
        self.assertEqual(
            conn.execute("SELECT key, ts FROM watch ORDER BY ts").fetchall(),
            [("w:aa:bb:cc:dd:ee:01", 10.0), ("w:aa:bb:cc:dd:ee:01", 20.0)],
        )
        self.assertEqual(
            conn.execute("SELECT name FROM sqlite_master WHERE name='__watch_new'").fetchall(),
            [],
        )
        conn.close()


class TestWatchNotesEndToEndAPI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_api_pk_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _create_legacy_unkeyed_db(self.db_path)

        now = time.time()
        self.bssid = "aa:bb:cc:dd:ee:01"
        self.key = "w:" + self.bssid
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (self.bssid, "TestNet", 6, 2437, -55, "WPA2", "Vendor", now - 600, now),
        )
        # Seed >= 3 rssi_hist points so field_bundle includes the key
        for offset in (180, 120, 60):
            conn.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)", (self.key, now - offset, -55.0))
        conn.commit()
        conn.close()

        self.token = "test-pk-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_auth_token = deck_server.AUTH_TOKEN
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
        deck_server.AUTH_TOKEN = self._orig_auth_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _api(self, method, path, body=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_repeated_watch_and_note_upserts_and_deletes_stay_consistent(self):
        # Repeated watch_add calls
        res1 = deck_server.do_action({"action": "watch_add", "key": self.key}, auth_token=self.token)
        res2 = deck_server.do_action({"action": "watch_add", "key": self.key}, auth_token=self.token)
        self.assertEqual(res1, {"ok": True})
        self.assertEqual(res2, {"ok": True})

        # Repeated note_set calls (previously caused contact_api to return stale "v1_old")
        res3 = deck_server.do_action({"action": "note_set", "key": self.key, "txt": "v1_old"}, auth_token=self.token)
        res4 = deck_server.do_action({"action": "note_set", "key": self.key, "txt": "v2_new"}, auth_token=self.token)
        self.assertEqual(res3, {"ok": True})
        self.assertEqual(res4, {"ok": True})

        # Verify DB has exactly 1 row per table
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM watch WHERE key=?", (self.key,)).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes WHERE key=?", (self.key,)).fetchone()[0], 1)
        finally:
            conn.close()

        # Verify all 4 read paths agree on single-row latest state
        qs = urllib.parse.urlencode({"key": self.key})
        status, contact = self._api("GET", f"/api/contact?{qs}")
        self.assertEqual(status, 200)
        self.assertEqual(contact["note"], "v2_new")
        self.assertTrue(contact["watch"])

        status, atlas_rows = self._api("GET", "/api/atlas")
        self.assertEqual(status, 200)
        matched = [r for r in atlas_rows if r["bssid"] == self.bssid]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["label"], "v2_new")

        status, meta = self._api("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["watch"], [self.key])

        status, field = self._api("GET", "/api/field")
        self.assertEqual(status, 200)
        self.assertEqual(field["watch"], [self.key])

        # Removing a watch via watch_del deletes the row and returns {"ok": True}
        del_watch = deck_server.do_action({"action": "watch_del", "key": self.key}, auth_token=self.token)
        self.assertEqual(del_watch, {"ok": True})

        # Clearing a note via empty txt deletes the row and returns {"ok": True}
        del_note = deck_server.do_action({"action": "note_set", "key": self.key, "txt": ""}, auth_token=self.token)
        self.assertEqual(del_note, {"ok": True})

        status, contact = self._api("GET", f"/api/contact?{qs}")
        self.assertEqual(status, 200)
        self.assertEqual(contact["note"], "")
        self.assertFalse(contact["watch"])

        status, atlas_rows = self._api("GET", "/api/atlas")
        self.assertEqual(status, 200)
        matched = [r for r in atlas_rows if r["bssid"] == self.bssid]
        self.assertEqual(matched[0]["label"], "")

        status, meta = self._api("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["watch"], [])

        status, field = self._api("GET", "/api/field")
        self.assertEqual(status, 200)
        self.assertEqual(field["watch"], [])


if __name__ == "__main__":
    unittest.main()
