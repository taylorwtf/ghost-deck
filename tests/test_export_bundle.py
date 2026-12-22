#!/usr/bin/env python3
"""Unit and integration tests for collision-safe exports, error surfacing, atomic manifests, and supervisor retries."""

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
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
        self.assertTrue(r1["complete"])
        self.assertTrue(r2["complete"])
        self.assertTrue(r3["complete"])
        self.assertFalse(r1["partial"])
        self.assertFalse(r2["partial"])
        self.assertFalse(r3["partial"])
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

    def test_bulk_export_streams_cursor_batches_and_chunked_sha256_without_fetchall(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE phy (ts REAL, rssi REAL)")
        conn.execute("CREATE TABLE mib (ts REAL, json TEXT)")
        conn.execute("CREATE TABLE paging (ts REAL, imsi TEXT)")
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT)")
        conn.execute("CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)")
        conn.executemany(
            "INSERT INTO cells VALUES (?, ?, ?)",
            [(float(i), "sim0", f"cell-{i}") for i in range(15)],
        )
        conn.executemany(
            "INSERT INTO wifi VALUES (?, ?)",
            [(f"aa:bb:cc:dd:ee:{i:02x}", f"net-{i}") for i in range(7)],
        )
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?)",
            [(1000.0 + i, 37.7 + i * 0.01, -122.4 - i * 0.01, 10.0 + i, 8, 35.0) for i in range(6)],
        )
        conn.commit()
        conn.close()

        orig_s2_db = deck_server.s2_db
        fetchmany_calls = []

        class _NoFetchallCursor:
            def __init__(self, inner):
                self._inner = inner

            @property
            def description(self):
                return self._inner.description

            def __iter__(self):
                return iter(self._inner)

            def fetchmany(self, size=1):
                fetchmany_calls.append(size)
                return self._inner.fetchmany(size)

            def fetchall(self):
                raise AssertionError("bulk export must not call fetchall()")

        class _NoFetchallConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                cur = self._inner.execute(sql, *args, **kwargs)
                if sql.strip().lower().startswith("select"):
                    return _NoFetchallCursor(cur)
                return cur

            def close(self):
                return self._inner.close()

        with mock.patch.object(deck_server, "EXPORT_BATCH_ROWS", 4), \
             mock.patch.object(deck_server, "EXPORT_HASH_CHUNK_BYTES", 32), \
             mock.patch.object(deck_server, "s2_db", side_effect=lambda: _NoFetchallConn(orig_s2_db())):
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertEqual(res["tables"], 7)
        self.assertEqual(res["errors"], {})
        self.assertTrue(fetchmany_calls)
        self.assertTrue(all(sz == 4 for sz in fetchmany_calls))

        manifest_path = os.path.join(res["dir"], "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["cells"][0], 15)
        self.assertEqual(manifest["wifi"][0], 7)
        self.assertEqual(manifest["gnss"][0], 6)
        for tbl in EXPORT_TABLES:
            csv_path = os.path.join(res["dir"], tbl + ".csv")
            with open(csv_path, "rb") as fh:
                expected_sha = hashlib.sha256(fh.read()).hexdigest()[:32]
            self.assertEqual(manifest[tbl][1], expected_sha)

    def test_http_export_endpoints_stream_csv_and_geojson_with_parity(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT)")
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.execute("CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)")
        conn.executemany(
            "INSERT INTO wifi VALUES (?, ?)",
            [(f"aa:bb:cc:dd:ee:{i:02x}", f"AP,{i}") for i in range(9)],
        )
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?)",
            [(1700000000.0 + i, 37.7 + i * 0.01, -122.4 - i * 0.01, 15.0 + i, 7 + i, 32.5) for i in range(7)],
        )
        conn.commit()
        conn.close()

        # Verify generators yield multiple chunks when batch_size is small
        with mock.patch.object(deck_server, "EXPORT_BATCH_ROWS", 3):
            csv_chunks = list(deck_server.iter_csv_export("wifi"))
            geo_chunks = list(deck_server.iter_geojson_export())
        self.assertGreater(len(csv_chunks), 3)
        self.assertGreater(len(geo_chunks), 3)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            with mock.patch.object(deck_server, "EXPORT_BATCH_ROWS", 3):
                req_wifi = urllib.request.Request(f"http://127.0.0.1:{port}/api/export/wifi", headers=headers)
                with urllib.request.urlopen(req_wifi, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "text/csv")
                    wifi_body = resp.read().decode("utf-8")
                self.assertEqual(wifi_body, deck_server.csv_export("wifi"))
                self.assertIn("AP;0", wifi_body)
                self.assertEqual(len(wifi_body.splitlines()), 10)

                req_geo = urllib.request.Request(f"http://127.0.0.1:{port}/api/export/geojson", headers=headers)
                with urllib.request.urlopen(req_geo, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "application/geo+json")
                    geo_body = resp.read().decode("utf-8")
                self.assertEqual(geo_body, deck_server.geojson_export())
                parsed = json.loads(geo_body)
                self.assertEqual(parsed["type"], "FeatureCollection")
                self.assertEqual(len(parsed["features"]), 7)
                self.assertEqual(parsed["features"][0]["geometry"]["coordinates"], [-122.4, 37.7])
                self.assertIn("note", parsed["meta"])

                # Empty table streams header only
                req_empty = urllib.request.Request(f"http://127.0.0.1:{port}/api/export/events", headers=headers)
                with urllib.request.urlopen(req_empty, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read().decode("utf-8"), "ts,src,kind,data")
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
        self.assertFalse(res["complete"])
        self.assertTrue(res["partial"])
        self.assertEqual(res["tables"], 6)
        self.assertIn("paging", res["errors"])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(closed_flags, [True])

        # No hidden staging directories remain in EXPORT_DIR and failed table CSV is absent
        self.assertEqual([d for d in os.listdir(self.export_dir) if d.startswith(".")], [])
        self.assertFalse(os.path.exists(os.path.join(res["dir"], "paging.csv")))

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
        # Create an empty SQLite DB with none of the export tables and 2 existing valid bundles
        _create_export_db(self.db_path, tables=())
        os.makedirs(self.export_dir, exist_ok=True)
        self._make_bundle("20261217_100001", payload_bytes=64)
        self._make_bundle("20261217_100002", payload_bytes=64)
        deck_server.EXPORT_MAX_BUNDLES = 2

        with mock.patch.object(deck_server, "_prune_exports", wraps=deck_server._prune_exports) as m_prune:
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertFalse(res["complete"])
        self.assertFalse(res["partial"])
        self.assertEqual(res["tables"], 0)
        self.assertNotIn("dir", res)
        self.assertEqual(set(res["errors"].keys()), set(EXPORT_TABLES))
        self.assertIn("err", res)
        self.assertEqual(m_prune.call_count, 0)
        # Zero new directories or hidden staging directories remain, and existing bundles are intact
        self.assertEqual(sorted(os.listdir(self.export_dir)), ["20261217_100001", "20261217_100002"])

    def test_unexpected_export_error_cleans_up_staging_and_skips_prune(self):
        _create_export_db(self.db_path)
        os.makedirs(self.export_dir, exist_ok=True)
        self._make_bundle("20261217_100001", payload_bytes=64)

        with mock.patch.object(deck_server, "s2_db", side_effect=sqlite3.OperationalError("database is locked")), \
             mock.patch.object(deck_server, "_prune_exports") as m_prune:
            res = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertIn("errors", res)
        self.assertIn("database is locked", res["err"])
        self.assertEqual(m_prune.call_count, 0)
        self.assertEqual(sorted(os.listdir(self.export_dir)), ["20261217_100001"])

        with mock.patch.object(deck_server.os, "replace", side_effect=OSError("disk full")), \
             mock.patch.object(deck_server, "_prune_exports") as m_prune2:
            res2 = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertFalse(res2["ok"])
        self.assertIn("errors", res2)
        self.assertIn("disk full", res2["err"])
        self.assertEqual(m_prune2.call_count, 0)
        self.assertEqual(sorted(os.listdir(self.export_dir)), ["20261217_100001"])

    def test_cleanup_stale_export_staging_removes_only_stale_staging_dirs(self):
        os.makedirs(self.export_dir, exist_ok=True)
        now = 1_700_000_000.0
        stale_dir = os.path.join(self.export_dir, deck_server._EXPORT_STAGING_PREFIX + "stale")
        fresh_dir = os.path.join(self.export_dir, deck_server._EXPORT_STAGING_PREFIX + "fresh")
        other_hidden = os.path.join(self.export_dir, ".other_hidden")
        valid_bundle = self._make_bundle("20261217_120000", payload_bytes=32)
        external_dir = os.path.join(self.tmpdir, "external_target")
        symlink_staging = os.path.join(self.export_dir, deck_server._EXPORT_STAGING_PREFIX + "link")

        for p in (stale_dir, fresh_dir, other_hidden, external_dir):
            os.makedirs(p, exist_ok=True)
        os.utime(stale_dir, (now - 7200, now - 7200))
        os.utime(fresh_dir, (now - 60, now - 60))
        os.utime(other_hidden, (now - 7200, now - 7200))
        os.symlink(external_dir, symlink_staging)

        removed = deck_server._cleanup_stale_export_staging(self.export_dir, max_age_sec=3600, now=now)

        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(stale_dir))
        self.assertTrue(os.path.isdir(fresh_dir))
        self.assertTrue(os.path.isdir(other_hidden))
        self.assertTrue(os.path.isdir(valid_bundle))
        self.assertTrue(os.path.islink(symlink_staging))
        self.assertTrue(os.path.isdir(external_dir))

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
        self.assertTrue(res["complete"])
        self.assertFalse(res["partial"])
        self.assertEqual(len(replace_calls), 1)
        src, dst = replace_calls[0]
        self.assertNotEqual(src, dst)
        self.assertEqual(os.path.basename(dst), "manifest.json")
        # Manifest was staged inside a hidden staging directory under EXPORT_DIR
        self.assertEqual(os.path.dirname(os.path.dirname(dst)), self.export_dir)
        self.assertTrue(os.path.basename(os.path.dirname(dst)).startswith("."))
        self.assertFalse(os.path.exists(src))
        # No leftover temp files in published export dir and no hidden staging dirs in EXPORT_DIR
        leftovers = [f for f in os.listdir(res["dir"]) if ".tmp." in f]
        self.assertEqual(leftovers, [])
        self.assertEqual([d for d in os.listdir(self.export_dir) if d.startswith(".")], [])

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

    def test_api_exports_ignores_hidden_staging_and_legacy_empty_bundles(self):
        os.makedirs(self.export_dir, exist_ok=True)
        self._make_bundle("20261217_120001", payload_bytes=32)
        self._make_bundle("20261217_120002", payload_bytes=32)
        # Hidden staging directory with populated manifest must be ignored
        self._make_bundle(deck_server._EXPORT_STAGING_PREFIX + "inflight", payload_bytes=32)
        # Legacy empty-manifest directory must be excluded
        empty_dir = os.path.join(self.export_dir, "20261217_120003")
        os.makedirs(empty_dir, exist_ok=True)
        with open(os.path.join(empty_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        # Legacy directory without manifest.json must be excluded
        os.makedirs(os.path.join(self.export_dir, "20261217_120004"), exist_ok=True)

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
            self.assertEqual(body["total"], 2)
            self.assertEqual(body["returned"], 2)
            self.assertEqual([item["dir"] for item in body["exports"]], ["20261217_120002", "20261217_120001"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_concurrent_exports_serialized_with_non_blocking_lock_and_busy_response(self):
        _create_export_db(self.db_path)

        entered = threading.Event()
        release = threading.Event()
        active_lock = threading.Lock()
        active = {"cur": 0, "max": 0}
        orig_s2_db = deck_server.s2_db

        def slow_s2_db():
            with active_lock:
                active["cur"] += 1
                if active["cur"] > active["max"]:
                    active["max"] = active["cur"]
            entered.set()
            release.wait(timeout=5.0)
            conn = orig_s2_db()

            class _TrackingClose:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, *args, **kwargs):
                    return self._inner.execute(*args, **kwargs)

                def close(self):
                    with active_lock:
                        active["cur"] -= 1
                    return self._inner.close()

            return _TrackingClose(conn)

        results = {}

        def run_first():
            results["first"] = deck_server.do_action({"action": "export"}, auth_token=self.token)

        with mock.patch.object(deck_server, "s2_db", side_effect=slow_s2_db):
            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(entered.wait(timeout=5.0), "First export did not enter s2_db")
            try:
                results["second"] = deck_server.do_action({"action": "export"}, auth_token=self.token)
            finally:
                release.set()
                t1.join(timeout=5.0)

        self.assertEqual(active["max"], 1)
        self.assertTrue(results["first"]["ok"])
        self.assertEqual(
            results["second"],
            {"ok": False, "busy": True, "err": "export already in progress"},
        )
        export_evts = [e for e in deck_server.STATE["last_evt"] if e["src"] == "EXPORT"]
        self.assertTrue(any("already in progress" in e["msg"] for e in export_evts))

        # Lock must be released after completion so subsequent exports succeed.
        r3 = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(r3["ok"])

    def test_export_lock_held_through_prune_and_released_after_error(self):
        _create_export_db(self.db_path)

        prune_entered = threading.Event()
        prune_release = threading.Event()
        orig_prune = deck_server._prune_exports

        def slow_prune(*args, **kwargs):
            prune_entered.set()
            prune_release.wait(timeout=5.0)
            return orig_prune(*args, **kwargs)

        res1 = {}

        def run_first():
            res1["out"] = deck_server.do_action({"action": "export"}, auth_token=self.token)

        with mock.patch.object(deck_server, "_prune_exports", side_effect=slow_prune):
            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(prune_entered.wait(timeout=5.0), "First export did not reach _prune_exports")
            try:
                busy_res = deck_server.do_action({"action": "export"}, auth_token=self.token)
            finally:
                prune_release.set()
                t1.join(timeout=5.0)

        self.assertTrue(res1["out"]["ok"])
        self.assertTrue(busy_res["busy"])
        self.assertFalse(busy_res["ok"])

        # Simulate an unexpected exception and ensure _EXPORT_LOCK is released in finally.
        with mock.patch.object(deck_server, "s2_db", side_effect=RuntimeError("boom")):
            err_res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertFalse(err_res["ok"])
        self.assertFalse(deck_server._EXPORT_LOCK.locked())

        ok_after = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(ok_after["ok"])

    def test_api_exports_includes_completeness_and_missing_tables(self):
        os.makedirs(self.export_dir, exist_ok=True)
        # Complete 7-table bundle
        complete_dir = os.path.join(self.export_dir, "20261221_143210")
        os.makedirs(complete_dir, exist_ok=True)
        complete_manifest = {t: [10, "a" * 32] for t in EXPORT_TABLES}
        with open(os.path.join(complete_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(complete_manifest, fh)

        # Partial 5-table bundle missing wifi and gnss
        partial_dir = os.path.join(self.export_dir, "20261222_000004")
        os.makedirs(partial_dir, exist_ok=True)
        partial_manifest = {t: [5, "b" * 32] for t in EXPORT_TABLES if t not in ("wifi", "gnss")}
        with open(os.path.join(partial_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(partial_manifest, fh)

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

            self.assertEqual(body["total"], 2)
            self.assertEqual(body["returned"], 2)
            by_dir = {item["dir"]: item for item in body["exports"]}

            c_item = by_dir["20261221_143210"]
            self.assertEqual(c_item["tables"], complete_manifest)
            self.assertTrue(c_item["complete"])
            self.assertFalse(c_item["partial"])
            self.assertEqual(c_item["missing_tables"], [])

            p_item = by_dir["20261222_000004"]
            self.assertEqual(p_item["tables"], partial_manifest)
            self.assertFalse(p_item["complete"])
            self.assertTrue(p_item["partial"])
            self.assertEqual(p_item["missing_tables"], ["wifi", "gnss"])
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

    def test_daily_export_returns_false_on_partial_errors_or_incomplete_flag(self):
        partial_payload = json.dumps({
            "ok": True,
            "tables": 6,
            "errors": {"paging": "no such table: paging"},
            "complete": False,
            "partial": True,
        }).encode("utf-8")
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(partial_payload),
             ):
            self.assertFalse(deck_supervisor.daily_export())

        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] daily_export partial errors:", log_text)
        self.assertIn("paging", log_text)

        incomplete_only = b'{"ok": true, "tables": 6, "errors": {}, "complete": false, "partial": true}'
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(incomplete_only),
             ):
            self.assertFalse(deck_supervisor.daily_export())

        complete_payload = b'{"ok": true, "tables": 7, "errors": {}, "complete": true, "partial": false}'
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(complete_payload),
             ):
            self.assertTrue(deck_supervisor.daily_export())

    def test_maybe_daily_export_retries_partial_export_after_cooldown_until_complete(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261217"
            if fmt == "%H%M":
                return "0003"
            return ""

        partial_resp = self._mock_response(json.dumps({
            "ok": True,
            "tables": 6,
            "errors": {"paging": "database table is locked"},
            "complete": False,
            "partial": True,
        }).encode("utf-8"))
        complete_resp = self._mock_response(json.dumps({
            "ok": True,
            "tables": 7,
            "errors": {},
            "complete": True,
            "partial": False,
        }).encode("utf-8"))

        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 side_effect=[partial_resp, complete_resp],
             ) as m_open:
            # 1st attempt is partial (6 of 7): must NOT advance last_export_day
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1000.0))
            self.assertIsNone(deck_supervisor.last_export_day)
            self.assertEqual(m_open.call_count, 1)

            # 30s later: within 60s cooldown, must NOT retry yet
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1030.0))
            self.assertIsNone(deck_supervisor.last_export_day)
            self.assertEqual(m_open.call_count, 1)

            # 60s later: retries and gets full 7-table export -> advances last_export_day
            self.assertTrue(deck_supervisor.maybe_daily_export(now=1060.0))
            self.assertEqual(deck_supervisor.last_export_day, "20261217")
            self.assertEqual(m_open.call_count, 2)

            # Another 60s later: already completed for today, no further retries
            self.assertFalse(deck_supervisor.maybe_daily_export(now=1120.0))
            self.assertEqual(m_open.call_count, 2)

    def test_daily_export_logs_skip_and_returns_false_on_busy_response(self):
        busy_payload = b'{"ok": false, "busy": true, "err": "export already in progress"}'
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 return_value=self._mock_response(busy_payload),
             ):
            ok = deck_supervisor.daily_export()

        self.assertFalse(ok)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] daily_export skipped:", log_text)
        self.assertIn("export already in progress", log_text)

    def test_maybe_daily_export_retries_after_cooldown_when_busy(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261222"
            if fmt == "%H%M":
                return "0002"
            return ""

        busy_resp = self._mock_response(b'{"ok": false, "busy": true, "err": "export already in progress"}')
        ok_resp = self._mock_response(b'{"ok": true, "tables": 7, "errors": {}, "complete": true, "partial": false}')

        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok123"), \
             mock.patch.object(
                 deck_supervisor.urllib.request,
                 "urlopen",
                 side_effect=[busy_resp, ok_resp],
             ) as m_open:
            # First attempt returns busy: must NOT advance last_export_day
            self.assertFalse(deck_supervisor.maybe_daily_export(now=5000.0))
            self.assertIsNone(deck_supervisor.last_export_day)
            self.assertEqual(m_open.call_count, 1)

            # Within 60s cooldown: must NOT retry yet
            self.assertFalse(deck_supervisor.maybe_daily_export(now=5030.0))
            self.assertEqual(m_open.call_count, 1)

            # After 60s cooldown: retries and succeeds
            self.assertTrue(deck_supervisor.maybe_daily_export(now=5060.0))
            self.assertEqual(deck_supervisor.last_export_day, "20261222")
            self.assertEqual(m_open.call_count, 2)


class TestFxExportUiAndEs5(unittest.TestCase):
    def _extract_fx_and_act_js(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        start = html.index("function renderFx(){")
        end = html.index("function renderFoot(s){", start)
        return html[start:end]

    def test_fx_and_act_js_is_strict_es5(self):
        snippet = self._extract_fx_and_act_js()
        self.assertNotIn("=>", snippet, "Arrow functions are not Chrome 56 ES5 safe")
        self.assertNotIn("`", snippet, "Template literals are not Chrome 56 ES5 safe")
        self.assertIsNone(re.search(r"\b(const|let)\b", snippet), "const/let are not Chrome 56 ES5 safe")

    def test_fx_partial_badges_and_shared_export_button_guards(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        snippet = self._extract_fx_and_act_js()
        harness = r"""
var assert = require("assert");
var M = { state: {} };
var VIEW = "fx";
var DIRTY = {};
var _LAST_FETCH = {};
function esc(s){
 return String(s==null?"":s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;")
  .replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}
function makeEl(id, text, attrs){
 var cls = {};
 var at = Object.assign({}, attrs || {});
 return {
  id: id,
  textContent: text || "",
  innerHTML: "",
  style: {},
  childNodes: [],
  onclick: null,
  classList: {
   add: function(c){ cls[c] = true; },
   remove: function(c){ delete cls[c]; },
   contains: function(c){ return !!cls[c]; }
  },
  getAttribute: function(k){ return Object.prototype.hasOwnProperty.call(at, k) ? at[k] : null; },
  setAttribute: function(k, v){ at[k] = String(v); },
  removeAttribute: function(k){ delete at[k]; }
 };
}
var actExportEl = makeEl("actExport", "EXPORT", { "data-a": "export", "data-label": "EXPORT" });
var btnExportEl = makeEl("btnExport", "EXPORT NOW (CSV + HASH MANIFEST)", { "data-label": "EXPORT NOW (CSV + HASH MANIFEST)" });
var actGridEl = makeEl("actGrid", "");
actGridEl.querySelector = function(sel){
 if (sel === '[data-a="export"]') return actExportEl;
 return null;
};
var elems = {
 fxLegend: makeEl("fxLegend", ""),
 exportsList: makeEl("exportsList", ""),
 actGrid: actGridEl,
 btnExport: btnExportEl,
 toast: makeEl("toast", "")
};
function $(id){ return elems[id] || null; }
var toasts = [];
var fetchCalls = [];
var pendingResolve = null;
var pendingReject = null;
function fetch(url, opts){
 fetchCalls.push({ url: url, opts: opts });
 return new Promise(function(resolve, reject){
  pendingResolve = resolve;
  pendingReject = reject;
 });
}
""" + snippet + r"""
var _origToast = toast;
toast = function(msg){ toasts.push(msg); };
loadExports = function(){};

// 1. Test renderFx with partial and complete bundles
FXLOADED = true;
FXEXPORTS = [
 {
  dir: "20261222_000004",
  tables: { cells: [142, "a"], phy: [890, "b"], mib: [310, "c"], paging: [64, "d"], events: [28, "e"] },
  complete: false,
  partial: true,
  missing_tables: ["wifi", "gnss"]
 },
 {
  dir: "20261221_143210",
  tables: { cells: [138, "a"], phy: [844, "b"], mib: [295, "c"], paging: [59, "d"], events: [24, "e"], wifi: [512, "f"], gnss: [45, "g"] },
  complete: true,
  partial: false,
  missing_tables: []
 }
];
FXEXPORTS_TOTAL = 2;
FXEXPORTS_RETURNED = 2;
renderFx();
var outHtml = elems.exportsList.innerHTML;
assert(outHtml.indexOf("20261222_000004") !== -1);
assert(outHtml.indexOf("fx-partial-badge\">PARTIAL</span>") !== -1, "Missing PARTIAL badge: " + outHtml);
assert(outHtml.indexOf("Missing: wifi, gnss") !== -1, "Missing table list absent: " + outHtml);
assert(outHtml.indexOf("20261221_143210") !== -1);
assert(outHtml.indexOf("fx-complete-lbl\">7/7 COMPLETE</span>") !== -1, "Missing 7/7 COMPLETE label: " + outHtml);

// 2. Test renderActs + btnExport onclick mutual disabling across ACT and FX
renderActs();
btnExportEl.onclick();
assert.strictEqual(fetchCalls.length, 1);
assert.strictEqual(ACT_INFLIGHT["export"], true);
assert.strictEqual(btnExportEl.getAttribute("aria-disabled"), "true");
assert.strictEqual(btnExportEl.textContent, "EXPORTING...");
assert(btnExportEl.classList.contains("busy"));
assert.strictEqual(actExportEl.getAttribute("aria-disabled"), "true");
assert.strictEqual(actExportEl.textContent, "EXPORTING...");
assert(actExportEl.classList.contains("busy"));

// Duplicate clicks from either FX or ACT must be ignored while in flight
btnExportEl.onclick();
act("export", "EXPORT");
assert.strictEqual(fetchCalls.length, 1);

// Settle with busy response -> both buttons restored, toast reports BUSY
pendingResolve({ json: function(){ return Promise.resolve({ ok: false, busy: true, err: "export already in progress" }); } });
setTimeout(function(){
 assert.strictEqual(ACT_INFLIGHT["export"], undefined);
 assert.strictEqual(btnExportEl.getAttribute("aria-disabled"), null);
 assert.strictEqual(btnExportEl.textContent, "EXPORT NOW (CSV + HASH MANIFEST)");
 assert(!btnExportEl.classList.contains("busy"));
 assert.strictEqual(actExportEl.getAttribute("aria-disabled"), null);
 assert.strictEqual(actExportEl.textContent, "EXPORT");
 assert(!actExportEl.classList.contains("busy"));
 assert(toasts[0].indexOf("BUSY - export already in progress") !== -1, "Unexpected toast: " + toasts[0]);

 // Trigger from ACT and reject with network error -> both buttons still restored
 act("export", "EXPORT");
 assert.strictEqual(fetchCalls.length, 2);
 assert.strictEqual(btnExportEl.getAttribute("aria-disabled"), "true");
 assert.strictEqual(actExportEl.getAttribute("aria-disabled"), "true");
 pendingReject(new Error("offline"));
 setTimeout(function(){
  assert.strictEqual(ACT_INFLIGHT["export"], undefined);
  assert.strictEqual(btnExportEl.getAttribute("aria-disabled"), null);
  assert.strictEqual(btnExportEl.textContent, "EXPORT NOW (CSV + HASH MANIFEST)");
  assert.strictEqual(actExportEl.getAttribute("aria-disabled"), null);
  assert.strictEqual(actExportEl.textContent, "EXPORT");
  process.exit(0);
 }, 10);
}, 10);
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Node UI harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
