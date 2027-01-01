#!/usr/bin/env python3
"""Unit tests for deck/db_helper.py and rf.db connection migration."""

import ast
import io
import os
import runpy
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import db_helper  # noqa: E402
import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import rf_watchdog  # noqa: E402


class _ClosingTracker:
    def __init__(self, real_conn):
        self._conn = real_conn
        self.closed = False
        self.executed = []
        self.rollbacks = 0

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, *args):
        self.executed.append(sql)
        return self._conn.execute(sql, *args)

    def executemany(self, sql, seq):
        return self._conn.executemany(sql, seq)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        self.rollbacks += 1
        return self._conn.rollback()

    def cursor(self):
        return self._conn.cursor()

    def close(self):
        self.closed = True
        return self._conn.close()


class TestDbHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="db_helper_test_")
        self.db_path = os.path.join(self.tmp.name, "rf.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_connect_rw_sets_wal_normal_sync_and_busy_timeout(self):
        connect_calls = []
        orig_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        with mock.patch.object(db_helper.sqlite3, "connect", side_effect=spy_connect):
            with db_helper.connect_rw(self.db_path) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                # SQLite synchronous=NORMAL is 1
                self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 15000)

        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][0], (self.db_path,))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        # Connection must be closed after exiting context manager
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_connect_rw_auto_vacuum_incremental_and_validation(self):
        with db_helper.connect_rw(self.db_path, auto_vacuum="INCREMENTAL") as conn:
            self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        with self.assertRaises(ValueError):
            with db_helper.connect_rw(self.db_path, auto_vacuum="INVALID"):
                pass

    def test_connect_rw_rollback_and_close_on_error_default_isolation(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn, tables=("notes",))
            conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("k1", "committed"))
            conn.commit()

        with self.assertRaises(RuntimeError):
            with db_helper.connect_rw(self.db_path) as conn:
                conn.execute("INSERT INTO notes(key, txt) VALUES(?, ?)", ("k2", "uncommitted"))
                raise RuntimeError("boom")

        # Connection must be closed after exception
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

        # Uncommitted insert must have been rolled back
        with db_helper.connect_ro(self.db_path) as ro:
            rows = ro.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
            self.assertEqual(rows, [("k1", "committed")])

    def test_connect_rw_isolation_level_none_begin_immediate_and_rollback(self):
        with db_helper.connect_rw(self.db_path, isolation_level=None) as conn:
            conn.execute("BEGIN IMMEDIATE")
            db_helper.ensure_schema(conn, tables=("phy",))
            conn.execute("INSERT INTO phy(ts, rssi) VALUES(?, ?)", (1000.0, -70))
            conn.execute("COMMIT")

        with self.assertRaises(RuntimeError):
            with db_helper.connect_rw(self.db_path, isolation_level=None) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO phy(ts, rssi) VALUES(?, ?)", (2000.0, -80))
                raise RuntimeError("abort batch")

        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

        with db_helper.connect_ro(self.db_path) as ro:
            rows = ro.execute("SELECT ts, rssi FROM phy").fetchall()
            self.assertEqual(rows, [(1000.0, -70)])

    def test_connect_ro_url_encodes_special_chars_and_enforces_readonly(self):
        special_dir = os.path.join(self.tmp.name, "dir with space#1?x=2%3")
        os.makedirs(special_dir, exist_ok=True)
        special_db = os.path.join(special_dir, "rf#test?a=1.db")

        with db_helper.connect_rw(special_db) as rw:
            db_helper.ensure_schema(rw, tables=("watch",))
            rw.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", 123.0))
            rw.commit()

        uri = db_helper.build_ro_uri(special_db)
        self.assertTrue(uri.startswith("file:"))
        self.assertTrue(uri.endswith("?mode=ro"))
        self.assertNotIn(" ", uri)
        self.assertNotIn("#", uri)
        self.assertEqual(uri.count("?"), 1)

        connect_calls = []
        orig_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        with mock.patch.object(db_helper.sqlite3, "connect", side_effect=spy_connect):
            with db_helper.connect_ro(special_db) as ro:
                self.assertEqual(ro.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
                rows = ro.execute("SELECT key, ts FROM watch").fetchall()
                self.assertEqual(rows, [("w:aa:bb:cc:dd:ee:ff", 123.0)])
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO watch(key, ts) VALUES(?, ?)", ("w:11", 456.0))

        self.assertEqual(len(connect_calls), 1)
        self.assertTrue(connect_calls[0][1].get("uri"))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        # Closed after exiting context manager
        with self.assertRaises(sqlite3.ProgrammingError):
            ro.execute("SELECT 1")

    def test_connect_ro_closes_on_query_error(self):
        with db_helper.connect_rw(self.db_path) as rw:
            db_helper.ensure_schema(rw)
            rw.commit()

        with self.assertRaises(sqlite3.OperationalError):
            with db_helper.connect_ro(self.db_path) as ro:
                ro.execute("SELECT * FROM nonexistent_table")

        with self.assertRaises(sqlite3.ProgrammingError):
            ro.execute("SELECT 1")

    def test_open_helpers_close_on_pragma_failure(self):
        with db_helper.connect_rw(self.db_path) as rw:
            rw.commit()

        orig_connect = sqlite3.connect
        trackers = []

        class _FailPragmaConn(_ClosingTracker):
            def execute(self, sql, *args):
                if sql.startswith("PRAGMA "):
                    raise sqlite3.OperationalError("simulated pragma failure")
                return super().execute(sql, *args)

        def fail_connect(*args, **kwargs):
            t = _FailPragmaConn(orig_connect(*args, **kwargs))
            trackers.append(t)
            return t

        with mock.patch.object(db_helper.sqlite3, "connect", side_effect=fail_connect):
            with self.assertRaises(sqlite3.OperationalError):
                db_helper.open_ro(self.db_path)
            with self.assertRaises(sqlite3.OperationalError):
                db_helper.open_rw(self.db_path)

        self.assertEqual(len(trackers), 2)
        self.assertTrue(all(t.closed for t in trackers))

    def test_ensure_schema_creates_all_12_tables_and_startup_indexes(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            # Idempotent second call
            db_helper.ensure_schema(conn)
            conn.commit()

            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            expected_tables = {
                "wifi",
                "events",
                "cells",
                "rssi_hist",
                "watch",
                "notes",
                "gnss",
                "sib1",
                "ring_manifest",
                "phy",
                "mib",
                "paging",
            }
            self.assertTrue(expected_tables.issubset(tables), f"Missing tables: {expected_tables - tables}")

            indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            for idx in ("idx_rssi_hist_ts", "idx_events_ts", "idx_cells_ts"):
                self.assertIn(idx, indexes)

    def test_ensure_schema_rejects_unknown_table(self):
        with db_helper.connect_rw(self.db_path) as conn:
            with self.assertRaises(ValueError):
                db_helper.ensure_schema(conn, tables=("not_a_real_table",))

    def test_no_direct_rfdb_sqlite3_connect_outside_db_helper(self):
        allowed_non_rfdb = {
            os.path.normpath(os.path.join(DECK_DIR, "db_helper.py")),
            os.path.normpath(os.path.join(DECK_DIR, "lab", "wifi_phy_probe.py")),
            os.path.normpath(os.path.join(DECK_DIR, "lab", "rf_room_map.py")),
            os.path.normpath(os.path.join(DECK_DIR, "lab", "gnss_probe", "verify.py")),
        }
        offenders = []
        for root, _dirs, files in os.walk(DECK_DIR):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                fpath = os.path.normpath(os.path.join(root, fname))
                if fpath in allowed_non_rfdb:
                    continue
                with open(fpath, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=fpath)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if (
                            node.func.attr == "connect"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "sqlite3"
                        ):
                            offenders.append(f"{os.path.relpath(fpath, REPO_ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [], f"Direct sqlite3.connect calls found outside db_helper.py: {offenders}")

    def test_migrated_callers_pragmas_and_close_guards(self):
        with mock.patch.object(deck_server, "RFDB", self.db_path):
            w = deck_server.wr_db()
            try:
                self.assertEqual(w.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
                self.assertEqual(w.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(w.execute("PRAGMA synchronous").fetchone()[0], 1)
                db_helper.ensure_schema(w)
                w.commit()
            finally:
                w.close()

            r = deck_server.s2_db()
            try:
                self.assertEqual(r.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
            finally:
                r.close()

        wd = rf_watchdog._open_db(self.db_path)
        try:
            self.assertEqual(wd.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
            self.assertEqual(wd.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(wd.execute("PRAGMA synchronous").fetchone()[0], 1)
        finally:
            wd.close()

        # Verify gnss_log and modem_log close connections on both success and failure
        orig_connect = sqlite3.connect
        trackers = []

        def track_connect(*args, **kwargs):
            t = _ClosingTracker(orig_connect(*args, **kwargs))
            trackers.append(t)
            return t

        with mock.patch.object(gnss_log, "RFDB", self.db_path), \
             mock.patch.object(modem_log, "RFDB", self.db_path), \
             mock.patch.object(db_helper.sqlite3, "connect", side_effect=track_connect):
            self.assertTrue(gnss_log.db_insert_fix(1000.0, {"lat": 37.7, "lon": -122.4, "alt_m": 10.0}))
            modem_log.evts_insert("test_evt", {"k": "v"})
            _ = modem_log.db_latest()

        self.assertEqual(len(trackers), 3)
        self.assertTrue(all(t.closed for t in trackers))

    def test_cli_inspectors_rfdb_and_db_inspect_print_and_close(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.execute("INSERT INTO cells(ts, sim, data) VALUES(?, ?, ?)", (1000.0, "READY", "[]"))
            conn.commit()

        orig_connect = sqlite3.connect
        trackers = []

        def track_connect(*args, **kwargs):
            t = _ClosingTracker(orig_connect(*args, **kwargs))
            trackers.append(t)
            return t

        # Test deck/rfdb.py
        buf = io.StringIO()
        with mock.patch("glob.glob", return_value=[self.db_path]), \
             mock.patch.object(db_helper.sqlite3, "connect", side_effect=track_connect), \
             redirect_stdout(buf):
            runpy.run_path(os.path.join(DECK_DIR, "rfdb.py"), run_name="__main__")
        out_rfdb = buf.getvalue()
        self.assertIn("rf.db:", out_rfdb)
        self.assertIn("tables:", out_rfdb)
        self.assertIn("cells", out_rfdb)

        # Test deck/db_inspect.py
        buf2 = io.StringIO()
        orig_connect_ro = db_helper.connect_ro
        with mock.patch.object(
            db_helper,
            "connect_ro",
            side_effect=lambda _p=None, **kw: orig_connect_ro(self.db_path, **kw),
        ), mock.patch.object(db_helper.sqlite3, "connect", side_effect=track_connect), redirect_stdout(buf2):
            runpy.run_path(os.path.join(DECK_DIR, "db_inspect.py"), run_name="__main__")
        out_inspect = buf2.getvalue()
        self.assertIn("TABLES", out_inspect)
        self.assertIn("cells 1", out_inspect)

        self.assertEqual(len(trackers), 2)
        self.assertTrue(all(t.closed for t in trackers))


if __name__ == "__main__":
    unittest.main()
