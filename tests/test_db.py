#!/usr/bin/env python3
"""Tests for centralized SQLite helpers, schema bootstrap, concurrency, and AST compliance."""

import ast
import contextlib
import io
import json
import os
import runpy
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import db as deck_db  # noqa: E402
import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import lte_decode  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402

EXPECTED_TABLES = {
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


class TestDeckDb(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_db_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")

    def test_init_schema_creates_all_12_tables_and_is_idempotent(self):
        deck_db.init_schema(self.db_path)
        deck_db.init_schema(self.db_path)

        with deck_db.ro_db(self.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(tables, EXPECTED_TABLES)
        self.assertEqual(journal_mode.lower(), "wal")

    def test_rw_db_pragmas_and_deterministic_close(self):
        with deck_db.rw_db(self.db_path) as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")
            self.assertEqual(busy_timeout, 15000)
            self.assertEqual(synchronous, 1)  # NORMAL == 1
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_rw_db_rolls_back_and_closes_on_exception(self):
        deck_db.init_schema(self.db_path)
        leaked_conn = None
        with self.assertRaises(RuntimeError):
            with deck_db.rw_db(self.db_path) as conn:
                leaked_conn = conn
                conn.execute(
                    "INSERT INTO events VALUES(?,?,?,?)",
                    (time.time(), "test", "SHOULD_ROLLBACK", "payload"),
                )
                raise RuntimeError("boom")

        with self.assertRaises(sqlite3.ProgrammingError):
            leaked_conn.execute("SELECT 1")

        with deck_db.ro_db(self.db_path) as conn:
            count = conn.execute(
                "SELECT count(*) FROM events WHERE kind='SHOULD_ROLLBACK'"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_ro_db_enforces_readonly_busy_timeout_and_close(self):
        deck_db.init_schema(self.db_path)
        leaked_conn = None
        with deck_db.ro_db(self.db_path) as conn:
            leaked_conn = conn
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(busy_timeout, 15000)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO events VALUES(1.0, 't', 'k', 'd')")

        with self.assertRaises(sqlite3.ProgrammingError):
            leaked_conn.execute("SELECT 1")

        with self.assertRaises(ValueError):
            with deck_db.ro_db(self.db_path) as conn:
                leaked_conn = conn
                raise ValueError("read error")
        with self.assertRaises(sqlite3.ProgrammingError):
            leaked_conn.execute("SELECT 1")

    def test_concurrent_reads_and_writes_no_locked_errors(self):
        deck_db.init_schema(self.db_path)
        errors = []
        stop = threading.Event()

        def writer(worker_id):
            try:
                for i in range(40):
                    with deck_db.rw_db(self.db_path) as conn:
                        conn.execute(
                            "INSERT INTO events VALUES(?,?,?,?)",
                            (time.time(), f"w{worker_id}", "TICK", str(i)),
                        )
                        conn.commit()
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                while not stop.is_set():
                    with deck_db.ro_db(self.db_path) as conn:
                        conn.execute("SELECT count(*) FROM events").fetchone()
                        conn.execute("SELECT count(*) FROM wifi").fetchone()
            except Exception as exc:
                errors.append(exc)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        writers = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in readers + writers:
            t.start()
        for t in writers:
            t.join(timeout=30)
        stop.set()
        for t in readers:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Concurrent DB errors: {errors!r}")
        with deck_db.ro_db(self.db_path) as conn:
            total = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        self.assertEqual(total, 160)

    def test_ast_audit_no_direct_sqlite_connect_outside_db_py(self):
        violations = []
        for root, _, files in os.walk(DECK_DIR):
            parts = root.split(os.sep)
            if "lte" in parts or "lab" in parts:
                # Exclude vendored third-party tools under deck/lte/ and experimental probes under deck/lab/
                continue
            for fname in sorted(files):
                if not fname.endswith(".py"):
                    continue
                fpath = os.path.join(root, fname)
                rel = os.path.relpath(fpath, DECK_DIR)
                if rel == "db.py":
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
                            violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(violations, [], f"Direct sqlite3.connect found: {violations}")

    def test_deck_server_all_db_callers_use_with_statement(self):
        server_path = os.path.join(DECK_DIR, "deck_server.py")
        with open(server_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=server_path)

        with_item_calls = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.With):
                for item in node.items:
                    if isinstance(item.context_expr, ast.Call):
                        with_item_calls.add(id(item.context_expr))

        unwrapped = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("s2_db", "wr_db")
                and id(node) not in with_item_calls
            ):
                unwrapped.append(f"{node.func.id}@L{node.lineno}")
        self.assertEqual(unwrapped, [], f"Unwrapped DB calls in deck_server.py: {unwrapped}")

    def test_deck_server_closes_connections_on_normal_and_error_paths(self):
        deck_db.init_schema(self.db_path)
        orig_rfdb = deck_server.RFDB
        orig_ro = deck_server.ro_db
        orig_rw = deck_server.rw_db
        orig_tok = deck_server.AUTH_TOKEN
        opened = []
        closed = []

        @contextlib.contextmanager
        def tracked_ro(path=deck_db.RFDB):
            with orig_ro(path) as conn:
                opened.append(("ro", conn))
                try:
                    yield conn
                finally:
                    closed.append(("ro", conn))

        @contextlib.contextmanager
        def tracked_rw(path=deck_db.RFDB):
            with orig_rw(path) as conn:
                opened.append(("rw", conn))
                try:
                    yield conn
                finally:
                    closed.append(("rw", conn))

        try:
            deck_server.RFDB = self.db_path
            deck_server.ro_db = tracked_ro
            deck_server.rw_db = tracked_rw
            deck_server.AUTH_TOKEN = "tok"

            # Normal paths
            deck_server.vault()
            deck_server.heat()
            deck_server.atlas()
            deck_server.lte_truth()
            deck_server.wifi_rows()
            deck_server.hist_bundle()
            deck_server.s2_bundle()
            deck_server.csv_export("wifi")
            deck_server.geojson_export()
            deck_server.insights_bundle()
            deck_server.field_bundle()
            deck_server.do_action({"action": "watch_add", "key": "w:aa:bb:cc:dd:ee:ff"}, auth_token="tok")
            deck_server.do_action({"action": "note_set", "key": "w:aa:bb:cc:dd:ee:ff", "txt": "lab"}, auth_token="tok")
            deck_server.do_action({"action": "watch_del", "key": "w:aa:bb:cc:dd:ee:ff"}, auth_token="tok")

            # Error path (nonexistent table triggers OperationalError inside with block)
            err_csv = deck_server.csv_export("nonexistent_table_xyz")
            self.assertIn("export unavailable", err_csv)
        finally:
            deck_server.RFDB = orig_rfdb
            deck_server.ro_db = orig_ro
            deck_server.rw_db = orig_rw
            deck_server.AUTH_TOKEN = orig_tok

        self.assertGreater(len(opened), 10)
        self.assertEqual(len(opened), len(closed))
        for _, conn in closed:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_writer_helpers_work_after_init_schema(self):
        orig_rf_db = rf_collector.DB
        orig_gnss_db = gnss_log.RFDB
        orig_modem_db = modem_log.RFDB
        orig_lte_db = lte_decode.RFDB
        try:
            rf_collector.DB = self.db_path
            gnss_log.RFDB = self.db_path
            modem_log.RFDB = self.db_path
            lte_decode.RFDB = self.db_path

            rf_collector.db_init()
            self.assertTrue(gnss_log.db_insert_fix(1000.0, {"lat": 37.7, "lon": -122.4, "alt_m": 10.0}))
            modem_log.evts_insert("modem_cell_new", {"pci": 101})
            lte_decode.db_upsert_obs(1001.0, "ABSENT", [{"pci": 101, "earfcn": 2050}])
            latest = modem_log.db_latest()
            self.assertIsInstance(latest, dict)

            with deck_db.ro_db(self.db_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM gnss").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM cells").fetchone()[0], 1)
        finally:
            rf_collector.DB = orig_rf_db
            gnss_log.RFDB = orig_gnss_db
            modem_log.RFDB = orig_modem_db
            lte_decode.RFDB = orig_lte_db

    def test_rf_watchdog_no_nested_write_connection_in_source(self):
        wd_path = os.path.join(DECK_DIR, "rf_watchdog.py")
        with open(wd_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src, filename=wd_path)
        rw_calls = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "rw_db"
        ]
        self.assertEqual(len(rw_calls), 1, f"Expected single outer rw_db call, got {rw_calls}")
        self.assertNotIn("db2", src)

    def test_db_inspect_runs_readonly_and_closes(self):
        deck_db.init_schema(self.db_path)
        orig_rfdb = deck_db.RFDB
        buf = io.StringIO()
        try:
            deck_db.RFDB = self.db_path
            with contextlib.redirect_stdout(buf):
                runpy.run_path(os.path.join(DECK_DIR, "db_inspect.py"))
        finally:
            deck_db.RFDB = orig_rfdb
        out = buf.getvalue()
        self.assertIn("TABLES", out)
        for tbl in EXPECTED_TABLES:
            self.assertIn(tbl, out)


if __name__ == "__main__":
    unittest.main()
