#!/usr/bin/env python3
"""Unit and integration tests for collision-safe exports, error surfacing, atomic manifests, and supervisor retries."""

import csv
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import warnings
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402


EXPORT_TABLES = ("cells", "phy", "mib", "paging", "events", "wifi", "gnss")


def _create_export_db(db_path, tables=EXPORT_TABLES):
    conn = sqlite3.connect(db_path)
    schemas = {
        "cells": "CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)",
        "phy": "CREATE TABLE phy (ts REAL, rssi REAL)",
        "mib": "CREATE TABLE mib (ts REAL, json TEXT)",
        "paging": "CREATE TABLE paging (ts REAL, imsi TEXT)",
        "events": "CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)",
        "wifi": "CREATE TABLE wifi (bssid TEXT, ssid TEXT)",
        "gnss": "CREATE TABLE gnss (ts REAL, lat REAL, lon REAL)",
    }
    inserts = {
        "cells": ("INSERT INTO cells VALUES (?, ?, ?)", (1.0, "sim0", "cell-a")),
        "phy": ("INSERT INTO phy VALUES (?, ?)", (2.0, -72.5)),
        "mib": ("INSERT INTO mib VALUES (?, ?)", (3.0, '{"sfn":1}')),
        "paging": ("INSERT INTO paging VALUES (?, ?)", (4.0, "00101")),
        "events": ("INSERT INTO events VALUES (?, ?, ?, ?)", (5.0, "RF", "INFO", "ok")),
        "wifi": ("INSERT INTO wifi VALUES (?, ?)", ("aa:bb:cc:dd:ee:ff", "ghost")),
        "gnss": ("INSERT INTO gnss VALUES (?, ?, ?)", (6.0, 37.7, -122.4)),
    }
    for t in tables:
        conn.execute(schemas[t])
        conn.execute(*inserts[t])
    conn.commit()
    conn.close()


class TestExportBundle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_export_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.token = "test-export-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_max_bundles = deck_server.EXPORT_MAX_BUNDLES
        self._orig_max_bytes = deck_server.EXPORT_MAX_BYTES
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_events = list(deck_server.STATE["last_evt"])

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.EXPORT_MAX_BUNDLES = 20
        deck_server.EXPORT_MAX_BYTES = 200 * 1024 * 1024
        deck_server.AUTH_TOKEN = self.token
        deck_server.STATE["last_evt"].clear()

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.EXPORT_MAX_BUNDLES = self._orig_max_bundles
        deck_server.EXPORT_MAX_BYTES = self._orig_max_bytes
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.STATE["last_evt"].clear()
        deck_server.STATE["last_evt"].extend(self._orig_events)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_same_second_repeated_exports_create_unique_compatible_bundles(self):
        _create_export_db(self.db_path)

        with mock.patch.object(deck_server.time, "strftime", return_value="20261217_120000"):
            r1 = deck_server.do_action({"action": "export"}, auth_token=self.token)
            r2 = deck_server.do_action({"action": "export"}, auth_token=self.token)
            r3 = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertTrue(r3["ok"])
        self.assertEqual(r1["tables"], 7)
        self.assertEqual(r2["tables"], 7)
        self.assertEqual(r3["tables"], 7)
        self.assertEqual(r1["errors"], {})
        self.assertEqual(r2["errors"], {})
        self.assertEqual(r3["errors"], {})

        names = [os.path.basename(r["dir"]) for r in (r1, r2, r3)]
        self.assertEqual(names, ["20261217_120000", "20261217_120000_2", "20261217_120000_3"])
        for name in names:
            self.assertTrue(all(ch.isalnum() or ch in "_-" for ch in name))

        # Verify /api/exports and /api/exportfile work with all generated bundle names
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/exports", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            dirs = [item["dir"] for item in listing["exports"]]
            self.assertEqual(dirs, ["20261217_120000_3", "20261217_120000_2", "20261217_120000"])

            for name in names:
                f_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/exportfile?dir={name}&table=wifi",
                    headers=headers,
                )
                with urllib.request.urlopen(f_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    csv_body = resp.read().decode("utf-8")
                self.assertIn("bssid,ssid", csv_body)
                self.assertIn("aa:bb:cc:dd:ee:ff,ghost", csv_body)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_partial_table_error_reports_errors_logs_event_and_closes_handles(self):
        # Omit 'paging' table to simulate a partial SQLite table error
        healthy_tables = tuple(t for t in EXPORT_TABLES if t != "paging")
        _create_export_db(self.db_path, tables=healthy_tables)

        closed_flags = []
        orig_s2_db = deck_server.s2_db

        class TrackingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def close(self):
                closed_flags.append(True)
                return self._inner.close()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with mock.patch.object(deck_server, "s2_db", side_effect=lambda: TrackingConn(orig_s2_db())):
                res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertEqual(res["tables"], 6)
        self.assertIn("paging", res["errors"])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(closed_flags, [True])

        # No ResourceWarning from unclosed file handles
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

        # Manifest has all 6 healthy tables with matching SHA256 prefixes
        manifest_path = os.path.join(res["dir"], "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(set(manifest.keys()), set(healthy_tables))
        for t in healthy_tables:
            csv_path = os.path.join(res["dir"], t + ".csv")
            with open(csv_path, "rb") as fh:
                expected_sha = hashlib.sha256(fh.read()).hexdigest()[:32]
            self.assertEqual(manifest[t], [1, expected_sha])

        # Event logged via evt()
        export_evts = [e for e in deck_server.STATE["last_evt"] if e["src"] == "EXPORT"]
        self.assertTrue(export_evts)
        self.assertIn("paging", export_evts[-1]["msg"])

    def test_zero_tables_exported_returns_ok_false(self):
        # Create an empty SQLite DB with none of the export tables
        _create_export_db(self.db_path, tables=())

        res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertEqual(res["tables"], 0)
        self.assertEqual(set(res["errors"].keys()), set(EXPORT_TABLES))
        self.assertIn("err", res)

        with open(os.path.join(res["dir"], "manifest.json"), "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {})

    def test_manifest_written_atomically_via_os_replace(self):
        _create_export_db(self.db_path)

        replace_calls = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replace_calls.append((src, dst))
            # Temp file must exist and contain valid JSON before replace
            self.assertTrue(os.path.exists(src))
            self.assertEqual(os.path.dirname(src), os.path.dirname(dst))
            with open(src, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(len(data), 7)
            return real_replace(src, dst)

        with mock.patch.object(deck_server.os, "replace", side_effect=spy_replace):
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertEqual(len(replace_calls), 1)
        src, dst = replace_calls[0]
        self.assertNotEqual(src, dst)
        self.assertEqual(os.path.basename(dst), "manifest.json")
        self.assertFalse(os.path.exists(src))
        # No leftover temp files in export dir
        leftovers = [f for f in os.listdir(res["dir"]) if ".tmp." in f]
        self.assertEqual(leftovers, [])

    def _make_bundle(self, name, payload_bytes=64):
        d = os.path.join(self.export_dir, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "cells.csv"), "wb") as fh:
            fh.write(b"x" * payload_bytes)
        with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"cells": [1, "0" * 32]}, fh)
        return d

    def test_count_cap_pruning_removes_oldest_and_reports_pruned_count(self):
        _create_export_db(self.db_path)
        deck_server.EXPORT_MAX_BUNDLES = 3

        timestamps = [
            "20261217_120001",
            "20261217_120002",
            "20261217_120003",
            "20261217_120004",
            "20261217_120005",
        ]
        results = []
        for ts in timestamps:
            with mock.patch.object(deck_server.time, "strftime", return_value=ts):
                results.append(deck_server.do_action({"action": "export"}, auth_token=self.token))

        self.assertEqual([r["pruned"] for r in results], [0, 0, 0, 1, 1])
        remaining = sorted(os.listdir(self.export_dir))
        self.assertEqual(remaining, ["20261217_120003", "20261217_120004", "20261217_120005"])

        export_evts = [e for e in deck_server.STATE["last_evt"] if e["src"] == "EXPORT"]
        self.assertTrue(any("pruned 1 old export bundle" in e["msg"] for e in export_evts))

    def test_byte_cap_pruning_removes_oldest_until_under_limit(self):
        os.makedirs(self.export_dir, exist_ok=True)
        self._make_bundle("20261217_120001", payload_bytes=400)
        self._make_bundle("20261217_120002", payload_bytes=400)
        self._make_bundle("20261217_120003", payload_bytes=400)
        newest = self._make_bundle("20261217_120004", payload_bytes=400)

        # Each bundle is ~430 bytes; cap at 950 bytes so only 2 newest fit
        res = deck_server._prune_exports(
            self.export_dir,
            keep_dir=newest,
            max_bundles=10,
            max_bytes=950,
        )
        self.assertEqual(res["pruned"], 2)
        self.assertEqual(res["errors"], [])
        self.assertEqual(sorted(os.listdir(self.export_dir)), ["20261217_120003", "20261217_120004"])

    def test_oldest_first_ordering_across_sequence_suffixes(self):
        os.makedirs(self.export_dir, exist_ok=True)
        for name in (
            "20261217_120000",
            "20261217_120000_2",
            "20261217_120000_3",
            "20261217_120000_9",
            "20261217_120000_10",
            "20261217_120000_11",
        ):
            self._make_bundle(name, payload_bytes=32)

        res = deck_server._prune_exports(
            self.export_dir,
            keep_dir=os.path.join(self.export_dir, "20261217_120000_11"),
            max_bundles=2,
            max_bytes=10 * 1024 * 1024,
        )
        self.assertEqual(res["pruned"], 4)
        # Numeric sequence ordering keeps _10 and _11 (not _3/_9 lexicographically)
        self.assertEqual(sorted(os.listdir(self.export_dir)), ["20261217_120000_10", "20261217_120000_11"])

    def test_symlink_and_non_bundle_entries_are_untouched_and_not_followed(self):
        os.makedirs(self.export_dir, exist_ok=True)
        external_dir = os.path.join(self.tmpdir, "external_keep")
        os.makedirs(external_dir, exist_ok=True)
        external_file = os.path.join(external_dir, "big.bin")
        with open(external_file, "wb") as fh:
            fh.write(b"Z" * 10000)

        # Symlink matching timestamp pattern pointing to external_dir
        sym_bundle = os.path.join(self.export_dir, "20261217_100000")
        os.symlink(external_dir, sym_bundle)

        # Non-bundle directory and non-bundle file
        notes_dir = os.path.join(self.export_dir, "notes_backup")
        os.makedirs(notes_dir, exist_ok=True)
        readme_file = os.path.join(self.export_dir, "README.txt")
        with open(readme_file, "w", encoding="utf-8") as fh:
            fh.write("keep me")

        # Real bundles, one containing an internal symlink to the huge external file
        b1 = self._make_bundle("20261217_120001", payload_bytes=50)
        b2 = self._make_bundle("20261217_120002", payload_bytes=50)
        os.symlink(external_file, os.path.join(b2, "linked_big.bin"))

        # Cap bytes at 500: both real bundles (~80 bytes each) easily fit if symlink isn't followed
        res = deck_server._prune_exports(
            self.export_dir,
            keep_dir=b2,
            max_bundles=2,
            max_bytes=500,
        )
        self.assertEqual(res["pruned"], 0)
        self.assertTrue(os.path.islink(sym_bundle))
        self.assertTrue(os.path.isdir(external_dir))
        self.assertTrue(os.path.isfile(external_file))
        self.assertTrue(os.path.isdir(notes_dir))
        self.assertTrue(os.path.isfile(readme_file))
        self.assertTrue(os.path.isdir(b1))
        self.assertTrue(os.path.isdir(b2))

        # Now cap bundles to 1: only b1 should be pruned; symlink and non-bundles stay intact
        res2 = deck_server._prune_exports(
            self.export_dir,
            keep_dir=b2,
            max_bundles=1,
            max_bytes=500,
        )
        self.assertEqual(res2["pruned"], 1)
        self.assertFalse(os.path.exists(b1))
        self.assertTrue(os.path.isdir(b2))
        self.assertTrue(os.path.islink(sym_bundle))
        self.assertTrue(os.path.isdir(external_dir))
        self.assertTrue(os.path.isdir(notes_dir))
        self.assertTrue(os.path.isfile(readme_file))

    def test_newest_bundle_preserved_even_when_exceeding_byte_cap(self):
        _create_export_db(self.db_path)
        os.makedirs(self.export_dir, exist_ok=True)
        old_b = self._make_bundle("20261217_100000", payload_bytes=100)
        deck_server.EXPORT_MAX_BYTES = 1  # Tiny byte cap

        with mock.patch.object(deck_server.time, "strftime", return_value="20261217_120000"):
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertEqual(res["pruned"], 1)
        self.assertFalse(os.path.exists(old_b))
        self.assertTrue(os.path.isdir(res["dir"]))

    def test_invalid_or_non_positive_env_overrides_fall_back_to_defaults(self):
        for bad in ("", "0", "-5", "not-an-int", "3.14"):
            with mock.patch.dict(os.environ, {"DECK_EXPORT_MAX_BUNDLES": bad}, clear=False):
                self.assertEqual(deck_server._parse_positive_int_env("DECK_EXPORT_MAX_BUNDLES", 20), 20)
        with mock.patch.dict(os.environ, {"DECK_EXPORT_MAX_BUNDLES": "42"}, clear=False):
            self.assertEqual(deck_server._parse_positive_int_env("DECK_EXPORT_MAX_BUNDLES", 20), 42)

    def test_prune_oserror_continues_remaining_bundles_and_keeps_export_ok(self):
        _create_export_db(self.db_path)
        os.makedirs(self.export_dir, exist_ok=True)
        b1 = self._make_bundle("20261217_100001", payload_bytes=64)
        b2 = self._make_bundle("20261217_100002", payload_bytes=64)
        deck_server.EXPORT_MAX_BUNDLES = 1

        real_rmtree = shutil.rmtree

        def flaky_rmtree(path, *args, **kwargs):
            if os.path.basename(path) == "20261217_100001":
                raise PermissionError("simulated rmtree failure")
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(deck_server.shutil, "rmtree", side_effect=flaky_rmtree), \
             mock.patch.object(deck_server.time, "strftime", return_value="20261217_120000"):
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertEqual(res["pruned"], 1)
        self.assertTrue(os.path.isdir(b1))
        self.assertFalse(os.path.exists(b2))
        self.assertTrue(os.path.isdir(res["dir"]))
        export_evts = [e for e in deck_server.STATE["last_evt"] if e["src"] == "EXPORT"]
        self.assertTrue(any("export prune errors" in e["msg"] for e in export_evts))

    def test_api_exports_missing_dir_returns_200_empty_and_counts(self):
        self.assertFalse(os.path.exists(self.export_dir))

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/exports", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body, {"exports": [], "total": 0, "returned": 0})
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_api_exports_returns_total_and_returned_metadata(self):
        os.makedirs(self.export_dir, exist_ok=True)
        for i in range(1, 26):
            self._make_bundle("20261217_1200%02d" % i, payload_bytes=32)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/exports", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["total"], 25)
            self.assertEqual(body["returned"], 20)
            self.assertEqual(len(body["exports"]), 20)
            self.assertEqual(body["exports"][0]["dir"], "20261217_120025")
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestSupervisorDailyExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sup_test_")
        self.log_path = os.path.join(self.tmpdir, "deck.log")
        self._orig_log = deck_supervisor.LOG
        self._orig_day = deck_supervisor.last_export_day
        self._orig_attempt = deck_supervisor.last_export_attempt

        deck_supervisor.LOG = self.log_path
        deck_supervisor.last_export_day = None
        deck_supervisor.last_export_attempt = None

    def tearDown(self):
        deck_supervisor.LOG = self._orig_log
        deck_supervisor.last_export_day = self._orig_day
        deck_supervisor.last_export_attempt = self._orig_attempt
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _mock_response(self, payload_bytes):
        cm = mock.MagicMock()
        cm.__enter__.return_value = io.BytesIO(payload_bytes)
        cm.__exit__.return_value = False
        return cm

    def test_daily_export_uses_60s_timeout_and_parses_ok(self):
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(b'{"ok": true, "tables": 7, "errors": {}}'),
             ) as m_open:
            ok = deck_supervisor.daily_export()

        self.assertTrue(ok)
        self.assertEqual(m_open.call_count, 1)
        _, kwargs = m_open.call_args
        self.assertEqual(kwargs.get("timeout"), 60)

    def test_daily_export_logs_non_ok_response_and_returns_false(self):
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value=""), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(b'{"ok": false, "err": "no tables exported"}'),
             ):
            ok = deck_supervisor.daily_export()

        self.assertFalse(ok)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] daily_export failed:", log_text)
        self.assertIn("no tables exported", log_text)

    def test_daily_export_logs_exception_and_returns_false(self):
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value=""), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 side_effect=urllib.error.URLError("connection refused"),
             ):
            ok = deck_supervisor.daily_export()

        self.assertFalse(ok)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] daily_export error:", log_text)
        self.assertIn("connection refused", log_text)

    def test_maybe_daily_export_retries_after_60s_cooldown_and_gates_last_export_day(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261217"
            if fmt == "%H%M":
                return "0003"
            return ""

        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor, "daily_export", side_effect=[False, True]) as m_exp:
            # First attempt fails: last_export_day must NOT advance
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1000.0))
            self.assertIsNone(deck_supervisor.last_export_day)
            self.assertEqual(m_exp.call_count, 1)

            # 30s later: within 60s cooldown, must NOT retry yet
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1030.0))
            self.assertEqual(m_exp.call_count, 1)

            # 60s later: cooldown elapsed, retries and succeeds -> advances last_export_day
            self.assertTrue(deck_supervisor.maybe_daily_export(now=1060.0))
            self.assertEqual(m_exp.call_count, 2)
            self.assertEqual(deck_supervisor.last_export_day, "20261217")

            # Another 60s later on same day: already succeeded, must NOT run again
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1120.0))
            self.assertEqual(m_exp.call_count, 2)

    def test_maybe_daily_export_skips_outside_midnight_window(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261217"
            if fmt == "%H%M":
                return "0010"
            return ""

        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor, "daily_export") as m_exp:
            self.assertFalse(deck_supervisor.maybe_daily_export(now=2000.0))
            self.assertEqual(m_exp.call_count, 0)
            self.assertIsNone(deck_supervisor.last_export_day)


class TestCsvExportHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_csv_harden_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.token = "test-csv-harden-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_events = list(deck_server.STATE["last_evt"])

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.STATE["last_evt"].clear()

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.STATE["last_evt"].clear()
        deck_server.STATE["last_evt"].extend(self._orig_events)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_adversarial_db(self):
        _create_export_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM wifi")
        conn.executemany(
            "INSERT INTO wifi (bssid, ssid) VALUES (?, ?)",
            [
                ("00:11:22:33:44:01", "=SUM(1;2)"),
                ("00:11:22:33:44:02", 'a, "quoted"\nline2\nline3'),
                ("00:11:22:33:44:03", None),
                ("00:11:22:33:44:04", "+cmd|' /C calc'!A0"),
                ("00:11:22:33:44:05", "-2+3"),
                ("00:11:22:33:44:06", "@SUM(A1:A2)"),
                ("00:11:22:33:44:07", "\tleading_tab"),
                ("00:11:22:33:44:08", "\rleading_cr"),
                ("00:11:22:33:44:09", "  =leading_space_formula"),
                ("00:11:22:33:44:10", "safe-normal-ap"),
            ],
        )
        conn.commit()
        conn.close()

    def test_sanitize_csv_cell_handles_formulas_whitespace_numbers_and_none(self):
        self.assertEqual(deck_server._sanitize_csv_cell(None), "")
        self.assertEqual(deck_server._sanitize_csv_cell(-72.5), -72.5)
        self.assertEqual(deck_server._sanitize_csv_cell(-122.4), -122.4)
        self.assertEqual(deck_server._sanitize_csv_cell(-50), -50)
        self.assertEqual(deck_server._sanitize_csv_cell(0), 0)
        self.assertEqual(deck_server._sanitize_csv_cell("normal"), "normal")
        self.assertEqual(deck_server._sanitize_csv_cell(""), "")
        for payload in (
            "=SUM(1;2)",
            "+1+1",
            "-1-1",
            "@SUM(1,2)",
            "\tfoo",
            "\rfoo",
            "  =1+1",
            "\n+cmd",
        ):
            self.assertEqual(
                deck_server._sanitize_csv_cell(payload),
                "'" + payload,
                f"Failed to neutralize {payload!r}",
            )

    def test_csv_export_quotes_newlines_commas_quotes_nulls_and_neutralizes_formulas(self):
        self._seed_adversarial_db()

        raw_csv = deck_server.csv_export("wifi")
        rows = list(csv.reader(io.StringIO(raw_csv)))

        # 1 header + 10 data rows: embedded newlines must NOT split rows
        self.assertEqual(len(rows), 11)
        self.assertEqual(rows[0], ["bssid", "ssid"])
        self.assertEqual(rows[1], ["00:11:22:33:44:01", "'=SUM(1;2)"])
        self.assertEqual(rows[2], ["00:11:22:33:44:02", 'a, "quoted"\nline2\nline3'])
        self.assertEqual(rows[3], ["00:11:22:33:44:03", ""])
        self.assertEqual(rows[4], ["00:11:22:33:44:04", "'+cmd|' /C calc'!A0"])
        self.assertEqual(rows[5], ["00:11:22:33:44:05", "'-2+3"])
        self.assertEqual(rows[6], ["00:11:22:33:44:06", "'@SUM(A1:A2)"])
        self.assertEqual(rows[7], ["00:11:22:33:44:07", "'\tleading_tab"])
        self.assertEqual(rows[8], ["00:11:22:33:44:08", "'\rleading_cr"])
        self.assertEqual(rows[9], ["00:11:22:33:44:09", "'  =leading_space_formula"])
        self.assertEqual(rows[10], ["00:11:22:33:44:10", "safe-normal-ap"])

    def test_csv_export_preserves_negative_numeric_fields(self):
        _create_export_db(self.db_path)

        raw_gnss = deck_server.csv_export("gnss")
        rows = list(csv.reader(io.StringIO(raw_gnss)))
        self.assertEqual(rows[0], ["ts", "lat", "lon"])
        self.assertEqual(rows[1], ["6.0", "37.7", "-122.4"])

    def test_csv_export_rejects_disallowed_tables(self):
        _create_export_db(self.db_path)
        for bad_table in ("sqlite_master", "phy", "wifi; DROP TABLE wifi", "", "WIFI"):
            with self.subTest(table=bad_table):
                with self.assertRaises(ValueError):
                    deck_server.csv_export(bad_table)

    def test_do_action_export_neutralizes_formulas_and_preserves_negative_numbers_and_manifest(self):
        self._seed_adversarial_db()

        res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tables"], 7)

        wifi_csv_path = os.path.join(res["dir"], "wifi.csv")
        with open(wifi_csv_path, "r", encoding="utf-8", newline="") as fh:
            wifi_rows = list(csv.reader(fh))
        self.assertEqual(len(wifi_rows), 11)
        self.assertEqual(wifi_rows[1], ["00:11:22:33:44:01", "'=SUM(1;2)"])
        self.assertEqual(wifi_rows[2], ["00:11:22:33:44:02", 'a, "quoted"\nline2\nline3'])
        self.assertEqual(wifi_rows[3], ["00:11:22:33:44:03", ""])
        self.assertEqual(wifi_rows[9], ["00:11:22:33:44:09", "'  =leading_space_formula"])

        # Negative numeric fields in phy.csv and gnss.csv must remain unprefixed
        with open(os.path.join(res["dir"], "phy.csv"), "r", encoding="utf-8", newline="") as fh:
            phy_rows = list(csv.reader(fh))
        self.assertEqual(phy_rows[1], ["2.0", "-72.5"])

        with open(os.path.join(res["dir"], "gnss.csv"), "r", encoding="utf-8", newline="") as fh:
            gnss_rows = list(csv.reader(fh))
        self.assertEqual(gnss_rows[1], ["6.0", "37.7", "-122.4"])

        # Manifest SHA-256 digest matches the sanitized wifi.csv bytes
        with open(os.path.join(res["dir"], "manifest.json"), "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        with open(wifi_csv_path, "rb") as fh:
            expected_sha = hashlib.sha256(fh.read()).hexdigest()[:32]
        self.assertEqual(manifest["wifi"], [10, expected_sha])

    def test_http_api_export_sets_download_headers_and_masks_errors(self):
        self._seed_adversarial_db()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            for kind in deck_server.CSV_EXPORT_TABLES:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/export/{kind}",
                    headers=headers,
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "text/csv; charset=utf-8")
                    self.assertEqual(
                        resp.headers.get("Content-Disposition"),
                        f'attachment; filename="{kind}.csv"',
                    )
                    body = resp.read().decode("utf-8")
                parsed = list(csv.reader(io.StringIO(body)))
                self.assertGreaterEqual(len(parsed), 2)

            # Disallowed table returns 404
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/export/sqlite_master",
                headers=headers,
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 404)

            # Database failure returns HTTP 500 with generic JSON error (no SQLite details leaked)
            conn = sqlite3.connect(self.db_path)
            conn.execute("DROP TABLE wifi")
            conn.commit()
            conn.close()

            err_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/export/wifi",
                headers=headers,
            )
            with self.assertLogs("deck_server", level="ERROR") as cm:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(err_req, timeout=5)
            self.assertEqual(ctx.exception.code, 500)
            err_body = ctx.exception.read().decode("utf-8")
            self.assertEqual(json.loads(err_body), {"error": "internal server error"})
            self.assertNotIn("no such table", err_body.lower())
            self.assertNotIn("sqlite", err_body.lower())
            self.assertTrue(any("/api/export/wifi" in msg for msg in cm.output))
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
