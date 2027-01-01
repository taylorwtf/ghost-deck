#!/usr/bin/env python3
"""Unit and integration tests for collision-safe exports, error surfacing, atomic manifests, and supervisor retries."""

import csv
import hashlib
import io
import json
import os
import shutil
import socket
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
                    self.assertEqual(resp.headers.get("Transfer-Encoding"), "chunked")
                    self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
                    wifi_body = resp.read().decode("utf-8")
                self.assertEqual(wifi_body, deck_server.csv_export("wifi"))
                self.assertIn('"AP,0"', wifi_body)
                rows = list(csv.reader(io.StringIO(wifi_body)))
                self.assertEqual(len(rows), 10)
                self.assertEqual(rows[0], ["bssid", "ssid"])
                self.assertEqual(rows[1], ["aa:bb:cc:dd:ee:00", "AP,0"])

                req_geo = urllib.request.Request(f"http://127.0.0.1:{port}/api/export/geojson", headers=headers)
                with urllib.request.urlopen(req_geo, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "application/geo+json")
                    self.assertEqual(resp.headers.get("Transfer-Encoding"), "chunked")
                    self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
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
                    self.assertEqual(resp.read().decode("utf-8"), "ts,src,kind,data\r\n")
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


class TestSupervisorDailyExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sup_test_")
        self.log_path = os.path.join(self.tmpdir, "deck.log")
        self._orig_log = deck_supervisor.LOG
        self._orig_expected_uid = deck_supervisor.EXPECTED_UID
        self._orig_day = deck_supervisor.last_export_day
        self._orig_attempt = deck_supervisor.last_export_attempt

        deck_supervisor.LOG = self.log_path
        deck_supervisor.EXPECTED_UID = os.getuid()
        deck_supervisor.last_export_day = None
        deck_supervisor.last_export_attempt = None

    def tearDown(self):
        deck_supervisor.LOG = self._orig_log
        deck_supervisor.EXPECTED_UID = self._orig_expected_uid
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


class TestResumableDownloadsAndChunkedStreaming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_resumable_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.export_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        self.token = "test-resumable-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_ring_dir = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.RING_DIR = self._orig_ring_dir
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_server(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, port

    def test_iter_csv_export_rfc4180_quoting_and_null_mapping(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT, note TEXT)")
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", 'Net, "Quoted"\nLine2', None),
        )
        conn.commit()
        conn.close()

        csv_text = deck_server.csv_export("wifi")
        rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertEqual(rows[0], ["bssid", "ssid", "note"])
        self.assertEqual(rows[1], ["aa:bb:cc:dd:ee:01", 'Net, "Quoted"\nLine2', ""])
        self.assertNotIn("None", csv_text)

    def test_api_export_db_startup_error_returns_503_json_before_200(self):
        # Empty DB missing 'wifi' and 'gnss' tables triggers sqlite3.OperationalError on startup
        conn = sqlite3.connect(self.db_path)
        conn.close()

        httpd, port = self._start_server()
        try:
            headers = {"Authorization": "Bearer " + self.token}
            for endpoint in ("/api/export/wifi", "/api/export/geojson"):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{endpoint}", headers=headers)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertIn(ctx.exception.code, (500, 503))
                err_payload = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertIn("error", err_payload)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_send_stream_emits_http11_chunked_wire_format_and_closes_on_disconnect(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT)")
        conn.executemany(
            "INSERT INTO wifi VALUES (?, ?)",
            [(f"aa:bb:cc:dd:ee:{i:02x}", f"AP,{i}") for i in range(6)],
        )
        conn.commit()
        conn.close()

        httpd, port = self._start_server()
        try:
            # Verify raw HTTP/1.1 wire framing ends with 0\r\n\r\n
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                raw_req = (
                    f"GET /api/export/wifi HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {self.token}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(raw_req)
                raw_resp = b""
                while True:
                    part = sock.recv(4096)
                    if not part:
                        break
                    raw_resp += part
            head, body = raw_resp.split(b"\r\n\r\n", 1)
            self.assertTrue(head.startswith(b"HTTP/1.1 200"), head[:80])
            self.assertIn(b"Transfer-Encoding: chunked", head)
            self.assertIn(b'Content-Disposition: attachment; filename="wifi.csv"', head)
            self.assertTrue(body.endswith(b"0\r\n\r\n"), body[-32:])
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Unit test: _send_stream closes generator cleanly when wfile.write raises BrokenPipeError
        closed = {"flag": False}

        def _gen():
            try:
                yield b"chunk-1"
                yield b"chunk-2"
            finally:
                closed["flag"] = True

        handler = deck_server.H.__new__(deck_server.H)
        handler.request_version = "HTTP/1.1"
        handler.protocol_version = "HTTP/1.0"
        handler.close_connection = False
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.wfile = mock.Mock()
        handler.wfile.write.side_effect = BrokenPipeError("client disconnected")

        handler._send_stream(200, _gen(), "text/csv")
        self.assertTrue(closed["flag"])
        self.assertEqual(handler.wfile.write.call_count, 1)

    def test_ring_and_exportfile_range_downloads_symlink_rejection_and_no_resource_warnings(self):
        ring_payload = bytes(range(256)) * 600  # 153,600 bytes (> 2x 64 KiB chunks)
        ring_file = os.path.join(self.ring_dir, "capture.pcap")
        with open(ring_file, "wb") as fh:
            fh.write(ring_payload)

        usb_payload = b"USB-RING-DATA-" * 100
        usb_file = os.path.join(self.usb_ring_dir, "usbcap.dlf")
        with open(usb_file, "wb") as fh:
            fh.write(usb_payload)

        outside_secret = os.path.join(self.tmpdir, "secret.txt")
        with open(outside_secret, "wb") as fh:
            fh.write(b"TOP-SECRET-OUTSIDE-ROOT")

        # Symlink inside RING_DIR pointing outside
        ring_symlink = os.path.join(self.ring_dir, "escape.pcap")
        os.symlink(outside_secret, ring_symlink)
        # Non-regular FIFO inside RING_DIR
        ring_fifo = os.path.join(self.ring_dir, "pipe.pcap")
        os.mkfifo(ring_fifo)

        # Bundle CSV + symlinks inside EXPORT_DIR
        bundle_dir = os.path.join(self.export_dir, "20261221_100000")
        os.makedirs(bundle_dir, exist_ok=True)
        csv_payload = ("bssid,ssid\r\n" + "".join(f"aa:bb:cc:dd:{i//256:02x}:{i%256:02x},net_{i}\r\n" for i in range(4000))).encode("utf-8")
        with open(os.path.join(bundle_dir, "wifi.csv"), "wb") as fh:
            fh.write(csv_payload)
        os.symlink(outside_secret, os.path.join(bundle_dir, "leak.csv"))
        symlink_dir = os.path.join(self.export_dir, "20261221_symlink")
        os.symlink(self.tmpdir, symlink_dir)

        httpd, port = self._start_server()
        headers = {"Authorization": "Bearer " + self.token}
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)

                # 1. Full 200 download on /ring/capture.pcap
                req = urllib.request.Request(f"http://127.0.0.1:{port}/ring/capture.pcap", headers=headers)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    self.assertIn('attachment; filename="capture.pcap"', resp.headers.get("Content-Disposition", ""))
                    self.assertEqual(resp.read(), ring_payload)

                # 2. Range 206 download (explicit range + open-ended resume) on /ring/capture.pcap
                req_r1 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ring/capture.pcap",
                    headers={**headers, "Range": "bytes=0-65535"},
                )
                with urllib.request.urlopen(req_r1, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Content-Range"), f"bytes 0-65535/{len(ring_payload)}")
                    part1 = resp.read()

                req_r2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ring/capture.pcap",
                    headers={**headers, "Range": "bytes=65536-"},
                )
                with urllib.request.urlopen(req_r2, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(
                        resp.headers.get("Content-Range"),
                        f"bytes 65536-{len(ring_payload) - 1}/{len(ring_payload)}",
                    )
                    part2 = resp.read()
                self.assertEqual(part1 + part2, ring_payload)

                # 3. USB ring prefix download
                req_usb = urllib.request.Request(f"http://127.0.0.1:{port}/ring/usb__usbcap.dlf", headers=headers)
                with urllib.request.urlopen(req_usb, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), usb_payload)

                # 4. /api/exportfile 200 + 206 Range + headers
                req_exp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/exportfile?dir=20261221_100000&table=wifi",
                    headers=headers,
                )
                with urllib.request.urlopen(req_exp, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
                    self.assertEqual(resp.read(), csv_payload)

                req_exp_rng = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/exportfile?dir=20261221_100000&table=wifi",
                    headers={**headers, "Range": "bytes=-128"},
                )
                with urllib.request.urlopen(req_exp_rng, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.read(), csv_payload[-128:])

                # 5. Unsatisfiable range returns 416
                req_416 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ring/capture.pcap",
                    headers={**headers, "Range": f"bytes={len(ring_payload) + 10}-"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_416:
                    urllib.request.urlopen(req_416, timeout=5)
                self.assertEqual(ctx_416.exception.code, 416)

                # 6. Symlink & non-regular file rejection -> 404
                for bad_path in (
                    "/ring/escape.pcap",
                    "/ring/pipe.pcap",
                    "/api/exportfile?dir=20261221_100000&table=leak",
                    "/api/exportfile?dir=20261221_symlink&table=secret",
                ):
                    req_bad = urllib.request.Request(f"http://127.0.0.1:{port}{bad_path}", headers=headers)
                    with self.assertRaises(urllib.error.HTTPError, msg=f"Expected 404 for {bad_path}") as ctx:
                        urllib.request.urlopen(req_bad, timeout=5)
                    self.assertEqual(ctx.exception.code, 404, bad_path)

                res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
                self.assertEqual(res_warnings, [], f"Unexpected ResourceWarnings: {res_warnings}")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
