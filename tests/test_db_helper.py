#!/usr/bin/env python3
"""Unit and integration tests for deck/db_helper.py and migrated rf.db call sites."""

import ast
import io
import json
import os
import runpy
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import db_helper  # noqa: E402
import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import rf_watchdog  # noqa: E402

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

EXPECTED_INDEXES = {
    "idx_rssi_hist_ts",
    "idx_rssi_hist_key_ts",
    "idx_events_ts",
    "idx_cells_ts",
}


class TestDbHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="db_helper_test_")
        self.db_path = os.path.join(self.tmp.name, "rf.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_connect_rw_applies_pragmas_and_closes_connection(self):
        with db_helper.connect_rw(self.db_path) as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")
            self.assertEqual(busy_timeout, 15000)
            self.assertEqual(synchronous, 1)  # NORMAL == 1
            db_helper.ensure_schema(conn)
            conn.commit()
            captured = conn

        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")

    def test_connect_ro_enforces_readonly_busy_timeout_and_url_encoded_paths(self):
        special_dir = os.path.join(self.tmp.name, "dir with spaces #1?%20")
        os.makedirs(special_dir, exist_ok=True)
        special_db = os.path.join(special_dir, "rf #1?test%.db")

        with db_helper.connect_rw(special_db) as conn:
            db_helper.ensure_schema(conn)
            conn.execute("INSERT INTO notes VALUES(?, ?)", ("k1", "v1"))
            conn.commit()

        with db_helper.connect_ro(special_db) as conn:
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(busy_timeout, 15000)
            row = conn.execute("SELECT txt FROM notes WHERE key='k1'").fetchone()
            self.assertEqual(row, ("v1",))
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO notes VALUES('k2', 'v2')")
            captured = conn

        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")

    def test_connect_ro_closes_on_exception(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.commit()

        captured = None
        with self.assertRaises(RuntimeError):
            with db_helper.connect_ro(self.db_path) as conn:
                captured = conn
                raise RuntimeError("boom")

        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")

    def test_connect_rw_rolls_back_and_closes_on_error_default_isolation(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.commit()

        captured = None
        with self.assertRaises(RuntimeError):
            with db_helper.connect_rw(self.db_path) as conn:
                captured = conn
                conn.execute("INSERT INTO notes VALUES('rollback_key', 'uncommitted')")
                raise RuntimeError("abort write")

        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")

        with db_helper.connect_ro(self.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            self.assertEqual(count, 0)

    def test_connect_rw_rolls_back_and_closes_on_error_explicit_transaction(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.commit()

        captured = None
        with self.assertRaises(RuntimeError):
            with db_helper.connect_rw(self.db_path, isolation_level=None) as conn:
                captured = conn
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO notes VALUES('explicit_key', 'uncommitted')")
                raise RuntimeError("abort explicit tx")

        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")

        with db_helper.connect_ro(self.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            self.assertEqual(count, 0)

    def test_ensure_schema_creates_all_12_tables_and_indexes_idempotently(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            db_helper.ensure_schema(conn)  # idempotent
            conn.commit()

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }

        self.assertTrue(EXPECTED_TABLES.issubset(tables), f"Missing tables: {EXPECTED_TABLES - tables}")
        self.assertTrue(EXPECTED_INDEXES.issubset(indexes), f"Missing indexes: {EXPECTED_INDEXES - indexes}")

    def test_no_direct_sqlite3_connect_for_rfdb_outside_db_helper(self):
        allowed_files = {
            os.path.normpath(os.path.join(DECK_DIR, "db_helper.py")),
            # Out-of-scope isolated lab databases (do not open rf.db)
            os.path.normpath(os.path.join(DECK_DIR, "lab", "wifi_phy_probe.py")),
            os.path.normpath(os.path.join(DECK_DIR, "lab", "gnss_probe", "verify.py")),
        }
        violations = []
        for root, _, files in os.walk(DECK_DIR):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                fpath = os.path.normpath(os.path.join(root, fname))
                if fpath in allowed_files:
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
                            violations.append(f"{os.path.relpath(fpath, REPO_ROOT)}:{node.lineno}")
        self.assertEqual(violations, [], f"Direct sqlite3.connect calls remain: {violations}")


class TestMigratedCallSites(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="db_helper_mig_")
        self.db_path = os.path.join(self.tmp.name, "rf.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_gnss_log_insert_and_close_on_error(self):
        conns = []
        orig_connect = sqlite3.connect

        class _TrackConn:
            def __init__(self, real, fail_insert=False):
                self._real = real
                self._fail_insert = fail_insert
                self.closed = False

            @property
            def in_transaction(self):
                return self._real.in_transaction

            def execute(self, sql, *args):
                if self._fail_insert and sql.strip().upper().startswith("INSERT"):
                    raise sqlite3.OperationalError("simulated insert error")
                return self._real.execute(sql, *args)

            def commit(self):
                return self._real.commit()

            def rollback(self):
                return self._real.rollback()

            def close(self):
                self.closed = True
                return self._real.close()

        def make_tracker(fail_insert):
            def _connect(*args, **kwargs):
                c = _TrackConn(orig_connect(*args, **kwargs), fail_insert=fail_insert)
                conns.append(c)
                return c
            return _connect

        with mock.patch.object(gnss_log, "RFDB", self.db_path):
            with mock.patch.object(sqlite3, "connect", side_effect=make_tracker(False)):
                ok = gnss_log.db_insert_fix(1700000000.0, {"lat": 37.5, "lon": -122.1, "alt_m": 12.0})
            self.assertTrue(ok)
            self.assertTrue(conns[-1].closed)

            with mock.patch.object(sqlite3, "connect", side_effect=make_tracker(True)):
                ok_err = gnss_log.db_insert_fix(1700000001.0, {"lat": 37.6, "lon": -122.2, "alt_m": 15.0})
            self.assertFalse(ok_err)
            self.assertTrue(conns[-1].closed)

        with db_helper.connect_ro(self.db_path) as conn:
            rows = conn.execute("SELECT ts, lat, lon, alt FROM gnss").fetchall()
            self.assertEqual(rows, [(1700000000.0, 37.5, -122.1, 12.0)])

    def test_modem_log_latest_and_evts_insert_close_on_success_and_error(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.execute("INSERT INTO phy VALUES(?, ?)", (100.0, -82))
            conn.commit()

        conns = []
        orig_connect = sqlite3.connect

        class _TrackConn:
            def __init__(self, real, fail_insert=False):
                self._real = real
                self._fail_insert = fail_insert
                self.closed = False

            @property
            def in_transaction(self):
                return self._real.in_transaction

            def execute(self, sql, *args):
                if self._fail_insert and sql.strip().upper().startswith("INSERT"):
                    raise sqlite3.OperationalError("simulated insert failure")
                return self._real.execute(sql, *args)

            def commit(self):
                return self._real.commit()

            def rollback(self):
                return self._real.rollback()

            def close(self):
                self.closed = True
                return self._real.close()

        def make_tracker(fail_insert=False):
            def _connect(*args, **kwargs):
                c = _TrackConn(orig_connect(*args, **kwargs), fail_insert=fail_insert)
                conns.append(c)
                return c
            return _connect

        with mock.patch.object(modem_log, "RFDB", self.db_path):
            with mock.patch.object(sqlite3, "connect", side_effect=make_tracker(False)):
                latest = modem_log.db_latest()
                modem_log.evts_insert("cell_new", {"pci": 42})
            self.assertEqual(latest.get("phy_last"), {"ts": 100.0, "rssi": -82})
            self.assertTrue(all(c.closed for c in conns))

            with mock.patch.object(sqlite3, "connect", side_effect=make_tracker(True)):
                modem_log.evts_insert("cell_err", {"pci": 99})
            self.assertTrue(conns[-1].closed)

        with db_helper.connect_ro(self.db_path) as conn:
            rows = conn.execute("SELECT src, kind, data FROM events").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "modem_log")
            self.assertEqual(rows[0][1], "cell_new")
            self.assertEqual(json.loads(rows[0][2]), {"pci": 42})

    def test_rf_watchdog_single_connection_on_mib_reconfig(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.commit()

        mib_obs = os.path.join(self.tmp.name, "mib_obs.json")
        with open(mib_obs, "w", encoding="utf-8") as fh:
            json.dump({"last": {"dl_bw": 100, "phich": 2, "part_earfcn": 2100}}, fh)

        connect_calls = []
        orig_connect = sqlite3.connect

        def counting_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        base = {
            "bssids": {},
            "ssid_bss": {},
            "mib": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950},
        }
        with mock.patch.multiple(
            rf_watchdog,
            DB=self.db_path,
            STATE=os.path.join(self.tmp.name, "deck_state.json"),
            LTE_STATE=os.path.join(self.tmp.name, "lte_state.json"),
            BASE=os.path.join(self.tmp.name, "watchdog.json"),
            OUT=os.path.join(self.tmp.name, "watchdog_state.json"),
            WD_RESET=os.path.join(self.tmp.name, "wd_reset"),
            MIB_OBS=mib_obs,
            PAGING_OBS=os.path.join(self.tmp.name, "paging_obs.json"),
        ), mock.patch.object(rf_watchdog, "ha_push"), \
           mock.patch.object(sqlite3, "connect", side_effect=counting_connect):
            rf_watchdog.ALERT_T.clear()
            base, alerts, dirty = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertEqual(len(connect_calls), 1)
        self.assertTrue(dirty)
        self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

        with db_helper.connect_ro(self.db_path) as conn:
            evts = conn.execute("SELECT kind FROM events WHERE kind='CELL_RECONFIG'").fetchall()
            self.assertEqual(len(evts), 1)

    def test_cli_inspectors_print_tables_and_close_readonly_connections(self):
        with db_helper.connect_rw(self.db_path) as conn:
            db_helper.ensure_schema(conn)
            conn.execute("INSERT INTO phy VALUES(?, ?)", (1700000000.0, -75))
            conn.commit()

        # Test deck/rfdb.py CLI execution
        rfdb_conns = []
        orig_open_ro = db_helper.open_ro

        def spy_open_ro(path=db_helper.DEFAULT_RFDB, timeout=db_helper.DEFAULT_TIMEOUT):
            c = orig_open_ro(path=path, timeout=timeout)
            rfdb_conns.append(c)
            return c

        buf = io.StringIO()
        with mock.patch("glob.glob", side_effect=lambda pat: [self.db_path] if pat == "/root/deck/rf.db" else []), \
             mock.patch.object(db_helper, "open_ro", side_effect=spy_open_ro), \
             redirect_stdout(buf):
            runpy.run_path(os.path.join(DECK_DIR, "rfdb.py"), run_name="__main__")

        out = buf.getvalue()
        self.assertIn("rf.db:", out)
        self.assertIn("tables:", out)
        self.assertIn("--- phy (rows=1)", out)
        self.assertEqual(len(rfdb_conns), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            rfdb_conns[0].execute("SELECT 1")

        # Test deck/db_inspect.py CLI execution
        inspect_conns = []

        def spy_open_ro_inspect(path=db_helper.DEFAULT_RFDB, timeout=db_helper.DEFAULT_TIMEOUT):
            # Redirect hardcoded /root/deck/rf.db to temp db_path
            c = orig_open_ro(path=self.db_path, timeout=timeout)
            inspect_conns.append(c)
            return c

        buf2 = io.StringIO()
        with mock.patch.object(db_helper, "open_ro", side_effect=spy_open_ro_inspect), \
             redirect_stdout(buf2):
            runpy.run_path(os.path.join(DECK_DIR, "db_inspect.py"), run_name="__main__")

        out2 = buf2.getvalue()
        self.assertIn("TABLES", out2)
        self.assertIn("phy 1", out2)
        self.assertEqual(len(inspect_conns), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            inspect_conns[0].execute("SELECT 1")


if __name__ == "__main__":
    unittest.main()
