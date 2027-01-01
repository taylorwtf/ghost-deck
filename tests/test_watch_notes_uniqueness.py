#!/usr/bin/env python3
"""Regression tests for watch and notes primary keys and legacy DB startup migration."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


class TestWatchNotesUniqueness(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="watch_notes_pk_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-watch-notes-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_collector_db = rf_collector.DB
        self._orig_server_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        rf_collector.DB = self.db_path
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = None
        self.thread = None

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        rf_collector.DB = self._orig_collector_db
        deck_server.RFDB = self._orig_server_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_server(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _get_json(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def _seed_legacy_keyless_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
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
        return conn

    def test_fresh_db_init_defines_primary_keys_on_watch_and_notes(self):
        conn = rf_collector.db_init()
        try:
            watch_pk = [r[1] for r in conn.execute("PRAGMA table_info(watch)").fetchall() if r[5] > 0]
            notes_pk = [r[1] for r in conn.execute("PRAGMA table_info(notes)").fetchall() if r[5] > 0]
            self.assertEqual(watch_pk, ["key"])
            self.assertEqual(notes_pk, ["key"])

            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            self.assertNotIn("idx_watch_key_unique", indexes)
            self.assertNotIn("idx_notes_key_unique", indexes)
        finally:
            conn.close()

    def test_do_action_and_apis_replace_notes_and_keep_watch_keys_unique(self):
        conn = rf_collector.db_init()
        conn.close()
        self._start_server()

        key = "w:aa:bb:cc:dd:ee:ff"

        # Repeated note_set calls must overwrite the existing row, not append duplicates.
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": key, "txt": "initial note"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": key, "txt": "updated note"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": key, "txt": "final note"},
                auth_token=self.token,
            ),
            {"ok": True},
        )

        # Repeated watch_add calls must replace the existing row, not append duplicates.
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": key}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": key}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:11:22:33:44:55:66"}, auth_token=self.token),
            {"ok": True},
        )

        with sqlite3.connect(self.db_path) as check:
            note_rows = check.execute("SELECT key, txt FROM notes WHERE key=?", (key,)).fetchall()
            watch_rows = check.execute("SELECT key FROM watch ORDER BY key").fetchall()
            self.assertEqual(note_rows, [(key, "final note")])
            self.assertEqual(watch_rows, [("w:11:22:33:44:55:66",), (key,)])

        contact = self._get_json(f"/api/contact?key={urllib.parse.quote(key)}")
        self.assertEqual(contact["note"], "final note")
        self.assertTrue(contact["watch"])

        field_data = deck_server.field_bundle()
        self.assertEqual(sorted(field_data["watch"]), ["w:11:22:33:44:55:66", key])
        self.assertEqual(len(field_data["watch"]), len(set(field_data["watch"])))

        meta = self._get_json("/api/meta")
        self.assertEqual(sorted(meta["watch"]), ["w:11:22:33:44:55:66", key])
        self.assertEqual(len(meta["watch"]), len(set(meta["watch"])))

    def test_legacy_keyless_db_migration_deduplicates_and_is_idempotent(self):
        legacy = self._seed_legacy_keyless_db()
        try:
            # Notes duplicates: keep highest rowid per key (including NULL keys).
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa", "first"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa", "second"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:bb", "only"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", (None, "null-old"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", (None, "null-new"))

            # Watch duplicates: keep latest ts, tie-broken by highest rowid (including NULL ts / NULL keys).
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa", 200.0))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa", 100.0))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa", 300.0))
            # Identical timestamps -> keep highest rowid.
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:tie", 500.0))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:tie", 500.0))
            # NULL ts vs non-NULL ts -> keep non-NULL ts.
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:nullts", None))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:nullts", 50.0))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:nullts", None))
            # Duplicate NULL keys -> keep latest ts.
            legacy.execute("INSERT INTO watch VALUES(?, ?)", (None, 10.0))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", (None, 25.0))
            legacy.commit()

            tie_max_rowid = legacy.execute(
                "SELECT MAX(rowid) FROM watch WHERE key='w:tie'"
            ).fetchone()[0]
        finally:
            legacy.close()

        # Hold a read-only WAL connection open (like deck_server.s2_db()) during migration.
        ro_conn = deck_server.s2_db()
        try:
            self.assertEqual(ro_conn.execute("SELECT COUNT(*) FROM notes WHERE key='w:aa'").fetchone()[0], 2)

            migrated = rf_collector.db_init()
            try:
                notes_rows = migrated.execute("SELECT key, txt FROM notes ORDER BY rowid").fetchall()
                self.assertEqual(
                    notes_rows,
                    [("w:aa", "second"), ("w:bb", "only"), (None, "null-new")],
                )

                watch_rows = migrated.execute("SELECT rowid, key, ts FROM watch ORDER BY rowid").fetchall()
                self.assertEqual(
                    [(k, ts) for _, k, ts in watch_rows],
                    [("w:aa", 300.0), ("w:tie", 500.0), ("w:nullts", 50.0), (None, 25.0)],
                )
                tie_remaining_rowid = [rid for rid, k, _ in watch_rows if k == "w:tie"][0]
                self.assertEqual(tie_remaining_rowid, tie_max_rowid)

                watch_pk = [r[1] for r in migrated.execute("PRAGMA table_info(watch)").fetchall() if r[5] > 0]
                notes_pk = [r[1] for r in migrated.execute("PRAGMA table_info(notes)").fetchall() if r[5] > 0]
                self.assertEqual(watch_pk, ["key"])
                self.assertEqual(notes_pk, ["key"])
                watch_ddl = migrated.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='watch'"
                ).fetchone()[0]
                notes_ddl = migrated.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='notes'"
                ).fetchone()[0]
                self.assertIn("COLLATE NOCASE", watch_ddl.upper())
                self.assertIn("COLLATE NOCASE", notes_ddl.upper())
            finally:
                migrated.close()

            # Existing read-only WAL connection continues to work cleanly after migration.
            self.assertEqual(
                ro_conn.execute("SELECT txt FROM notes WHERE key='w:aa'").fetchone(),
                ("second",),
            )
        finally:
            ro_conn.close()

        # Repeated db_init() calls are idempotent.
        again = rf_collector.db_init()
        try:
            self.assertEqual(
                again.execute("SELECT key, txt FROM notes ORDER BY rowid").fetchall(),
                [("w:aa", "second"), ("w:bb", "only"), (None, "null-new")],
            )
            self.assertEqual(
                again.execute("SELECT key, ts FROM watch ORDER BY rowid").fetchall(),
                [("w:aa", 300.0), ("w:tie", 500.0), ("w:nullts", 50.0), (None, 25.0)],
            )
        finally:
            again.close()

        # Subsequent do_action() calls on the migrated legacy DB replace rows cleanly.
        self._start_server()
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:aa", "txt": "post-migration"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:aa"}, auth_token=self.token),
            {"ok": True},
        )

        contact = self._get_json("/api/contact?key=w%3Aaa")
        self.assertEqual(contact["note"], "post-migration")
        self.assertTrue(contact["watch"])

        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"].count("w:aa"), 1)
        field_data = deck_server.field_bundle()
        self.assertEqual(field_data["watch"].count("w:aa"), 1)

    def test_contact_api_matches_legacy_wifi_keys_and_prefers_canonical(self):
        conn = self._seed_legacy_keyless_db()
        try:
            conn.execute("INSERT INTO notes VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", "legacy uppercase note"))
            conn.execute("INSERT INTO watch VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", 100.0))
            conn.execute("INSERT INTO notes VALUES(?, ?)", (" w: 11:22:33:44:55:66 ", "legacy padded note"))
            conn.execute("INSERT INTO watch VALUES(?, ?)", (" w: 11:22:33:44:55:66 ", 200.0))
            conn.execute("INSERT INTO notes VALUES(?, ?)", ("w:de:ad:be:ef:00:01", "canonical note"))
            conn.execute("INSERT INTO notes VALUES(?, ?)", ("w:DE:AD:BE:EF:00:01", "newer legacy note"))
            conn.commit()
        finally:
            conn.close()

        self._start_server()

        # Legacy uppercase w: row is returned for both lowercase and uppercase queries.
        lower_contact = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:ff')}")
        self.assertEqual(lower_contact["key"], "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(lower_contact["note"], "legacy uppercase note")
        self.assertTrue(lower_contact["watch"])

        upper_contact = self._get_json(f"/api/contact?key={urllib.parse.quote('w:AA:BB:CC:DD:EE:FF')}")
        self.assertEqual(upper_contact["key"], "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(upper_contact["note"], "legacy uppercase note")
        self.assertTrue(upper_contact["watch"])

        # Whitespace-padded legacy w: row is also matched.
        padded_contact = self._get_json(f"/api/contact?key={urllib.parse.quote('w:11:22:33:44:55:66')}")
        self.assertEqual(padded_contact["note"], "legacy padded note")
        self.assertTrue(padded_contact["watch"])

        # Exact canonical row overrides a legacy row even when the legacy row has a higher rowid.
        canon_contact = self._get_json(f"/api/contact?key={urllib.parse.quote('w:de:ad:be:ef:00:01')}")
        self.assertEqual(canon_contact["note"], "canonical note")
        self.assertFalse(canon_contact["watch"])

        # contact_api remains read-only and does not mutate the legacy rows.
        with sqlite3.connect(self.db_path) as check:
            watch_keys = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY rowid").fetchall()]
            self.assertEqual(watch_keys, ["w:AA:BB:CC:DD:EE:FF", " w: 11:22:33:44:55:66 "])

    def test_watch_add_cleans_up_legacy_wifi_variants_to_single_canonical_row(self):
        conn = rf_collector.db_init()
        try:
            conn.execute("INSERT INTO watch VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", 100.0))
            conn.execute("INSERT INTO watch VALUES(?, ?)", (" w: Aa:Bb:Cc:Dd:Ee:Ff ", 150.0))
            conn.execute("INSERT INTO watch VALUES(?, ?)", ("w:99:88:77:66:55:44", 200.0))
            conn.commit()
        finally:
            conn.close()

        self._start_server()

        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:FF"}, auth_token=self.token),
            {"ok": True},
        )

        with sqlite3.connect(self.db_path) as check:
            watch_rows = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key").fetchall()]
            self.assertEqual(watch_rows, ["w:99:88:77:66:55:44", "w:aa:bb:cc:dd:ee:ff"])

        contact = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:ff')}")
        self.assertTrue(contact["watch"])
        meta = self._get_json("/api/meta")
        self.assertEqual(sorted(meta["watch"]), ["w:99:88:77:66:55:44", "w:aa:bb:cc:dd:ee:ff"])


if __name__ == "__main__":
    unittest.main()
