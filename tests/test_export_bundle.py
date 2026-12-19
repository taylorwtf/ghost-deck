#!/usr/bin/env python3
"""Unit and integration tests for collision-safe exports, error surfacing, atomic manifests, and supervisor retries."""

import hashlib
import io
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


class TestSupervisorDailyExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sup_test_")
        os.chmod(self.tmpdir, 0o700)
        self.log_path = os.path.join(self.tmpdir, "deck.log")
        self._orig_log = deck_supervisor.LOG
        self._orig_expected_uid = deck_supervisor.EXPECTED_UID
        self._orig_last_sntp = deck_supervisor.last_sntp
        self._orig_day = deck_supervisor.last_export_day
        self._orig_attempt = deck_supervisor.last_export_attempt
        self._orig_export_thread = deck_supervisor._EXPORT_THREAD

        deck_supervisor.LOG = self.log_path
        deck_supervisor.EXPECTED_UID = os.getuid()
        deck_supervisor.last_export_day = None
        deck_supervisor.last_export_attempt = None
        deck_supervisor._EXPORT_THREAD = None

    def tearDown(self):
        worker = deck_supervisor._EXPORT_THREAD
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        deck_supervisor.LOG = self._orig_log
        deck_supervisor.EXPECTED_UID = self._orig_expected_uid
        deck_supervisor.last_sntp = self._orig_last_sntp
        deck_supervisor.last_export_day = self._orig_day
        deck_supervisor.last_export_attempt = self._orig_attempt
        deck_supervisor._EXPORT_THREAD = self._orig_export_thread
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

    def test_maybe_daily_export_retries_after_backward_wall_clock_step(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261217"
            if fmt == "%H%M":
                return "0003"
            return ""

        wall_times = iter([1765000500.0, 1765000230.0, 1765000260.0])
        mono_times = iter([100.0, 130.0, 160.0])

        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor.time, "time", side_effect=lambda: next(wall_times)), \
             mock.patch.object(deck_supervisor.time, "monotonic", side_effect=lambda: next(mono_times)), \
             mock.patch.object(deck_supervisor, "daily_export", side_effect=[False, True]) as m_exp:
            # First attempt fails at monotonic=100
            self.assertFalse(deck_supervisor.maybe_daily_export())
            self.assertEqual(m_exp.call_count, 1)

            # Wall clock stepped backward by 270s, monotonic=130 (<60s cooldown): skip
            self.assertFalse(deck_supervisor.maybe_daily_export())
            self.assertEqual(m_exp.call_count, 1)

            # Wall clock still behind initial time, monotonic=160 (>=60s cooldown): retries and succeeds
            self.assertTrue(deck_supervisor.maybe_daily_export())
            self.assertEqual(m_exp.call_count, 2)
            self.assertEqual(deck_supervisor.last_export_day, "20261217")

    def test_run_cycle_dispatches_daily_export_async_single_flight(self):
        def fake_strftime(fmt):
            if fmt == "%Y%m%d":
                return "20261217"
            if fmt == "%H%M":
                return "0002"
            return ""

        started = threading.Event()
        release = threading.Event()
        export_calls = []

        def slow_export():
            export_calls.append(threading.current_thread().name)
            started.set()
            release.wait(timeout=5.0)
            return True

        deck_supervisor.last_sntp = 500.0
        with mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime), \
             mock.patch.object(deck_supervisor, "snapshot_proc", return_value=[]), \
             mock.patch.object(deck_supervisor, "is_kiosk_alive", return_value=True), \
             mock.patch.object(deck_supervisor, "check_ble_poll_target", return_value=(False, "absent")), \
             mock.patch.object(deck_supervisor, "sntp") as m_sntp, \
             mock.patch.object(deck_supervisor, "daily_export", side_effect=slow_export):
            t0 = time.monotonic()
            deck_supervisor.run_cycle(
                daemons=[],
                log_path=self.log_path,
                expected_uid=os.getuid(),
                refusal_state={},
                now=500.0,
                run_periodic=True,
                enable_wifi_motion_lab=False,
            )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(len(export_calls), 1)
            m_sntp.assert_not_called()

            # Second cycle even after cooldown must NOT spawn a duplicate export while first is in flight
            deck_supervisor.run_cycle(
                daemons=[],
                log_path=self.log_path,
                expected_uid=os.getuid(),
                refusal_state={},
                now=600.0,
                run_periodic=True,
                enable_wifi_motion_lab=False,
            )
            self.assertEqual(len(export_calls), 1)

            worker = deck_supervisor._EXPORT_THREAD
            self.assertIsNotNone(worker)
            self.assertTrue(worker.daemon)
            release.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(deck_supervisor.last_export_day, "20261217")

            # Subsequent cycle on same day does not re-dispatch after completion
            deck_supervisor.run_cycle(
                daemons=[],
                log_path=self.log_path,
                expected_uid=os.getuid(),
                refusal_state={},
                now=700.0,
                run_periodic=True,
                enable_wifi_motion_lab=False,
            )
            self.assertEqual(len(export_calls), 1)


if __name__ == "__main__":
    unittest.main()
