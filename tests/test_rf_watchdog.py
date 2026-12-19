#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py atomic writes, baseline resets, deduplication, migration, watchlist fix, and dirty-gated writes."""

import ast
import errno
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


def _init_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestAtomicWriteJson(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_call_order_flush_fsync_replace_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        events = []
        active_file_fds = set()
        active_dir_fds = set()

        orig_ntf = tempfile.NamedTemporaryFile
        orig_fsync = os.fsync
        orig_replace = os.replace
        orig_open = os.open
        orig_close = os.close

        class RecordingFileWrapper:
            def __init__(self, inner):
                self._inner = inner
                self._fd = None

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def flush(self):
                events.append("flush")
                return self._inner.flush()

            def __enter__(self):
                self._inner.__enter__()
                self._fd = self._inner.fileno()
                active_file_fds.add(self._fd)
                return self

            def __exit__(self, exc_type, exc, tb):
                try:
                    return self._inner.__exit__(exc_type, exc, tb)
                finally:
                    active_file_fds.discard(self._fd)

        def fake_ntf(*args, **kwargs):
            return RecordingFileWrapper(orig_ntf(*args, **kwargs))

        def fake_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if os.path.abspath(path) == os.path.abspath(self.tmpdir.name):
                active_dir_fds.add(fd)
            return fd

        def fake_close(fd):
            active_dir_fds.discard(fd)
            return orig_close(fd)

        def fake_fsync(fd):
            if fd in active_file_fds:
                events.append("file_fsync")
            elif fd in active_dir_fds:
                events.append("dir_fsync")
            else:
                events.append("other_fsync")
            return orig_fsync(fd)

        def fake_replace(src, dst):
            events.append("replace")
            return orig_replace(src, dst)

        payload = {"watch": "LIVE", "baseline_bssids": 3}
        with mock.patch("tempfile.NamedTemporaryFile", side_effect=fake_ntf), \
             mock.patch("os.open", side_effect=fake_open), \
             mock.patch("os.close", side_effect=fake_close), \
             mock.patch("os.fsync", side_effect=fake_fsync), \
             mock.patch("os.replace", side_effect=fake_replace):
            rf_watchdog.atomic_write_json(target, payload)

        self.assertEqual(events, ["flush", "file_fsync", "replace", "dir_fsync"])
        with open(target, encoding="utf-8") as f:
            self.assertEqual(json.load(f), payload)
        self.assertEqual(os.listdir(self.tmpdir.name), ["state.json"])

    def test_cleans_up_temp_file_on_write_error(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        # Non-JSON-serializable object triggers TypeError during json.dump
        with self.assertRaises(TypeError):
            rf_watchdog.atomic_write_json(target, {"bad": object()})

        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_cleans_up_temp_file_on_fsync_error(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        with mock.patch("os.fsync", side_effect=OSError(errno.EIO, "disk I/O error")):
            with self.assertRaises(OSError) as ctx:
                rf_watchdog.atomic_write_json(target, {"ok": True})
        self.assertEqual(ctx.exception.errno, errno.EIO)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_ignores_einval_on_parent_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        orig_fsync = os.fsync
        calls = {"count": 0}

        def fsync_einval_on_dir(fd):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EINVAL, "Invalid argument")
            return orig_fsync(fd)

        with mock.patch("os.fsync", side_effect=fsync_einval_on_dir):
            rf_watchdog.atomic_write_json(target, {"k": "v"})

        self.assertEqual(calls["count"], 2)
        with open(target, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"k": "v"})

    def test_propagates_non_einval_on_parent_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        orig_fsync = os.fsync
        calls = {"count": 0}

        def fsync_eio_on_dir(fd):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EIO, "I/O error")
            return orig_fsync(fd)

        with mock.patch("os.fsync", side_effect=fsync_eio_on_dir):
            with self.assertRaises(OSError) as ctx:
                rf_watchdog.atomic_write_json(target, {"k": "v"})

        self.assertEqual(ctx.exception.errno, errno.EIO)


class TestLoadBaseline(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_missing_baseline_returns_empty_without_stderr(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertEqual(err.getvalue(), "")

    def test_valid_baseline_loads_cleanly(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        expected = {"bssids": {"aa:bb": {"ssid": "net", "first": 1}}, "ssid_bss": {}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(expected, f)
        base = rf_watchdog.load_baseline(path)
        self.assertEqual(base, expected)

    def test_corrupt_baseline_is_backed_up_and_logged(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        corrupt_text = '{"bssids": {"aa:bb": '
        with open(path, "w", encoding="utf-8") as f:
            f.write(corrupt_text)

        err = io.StringIO()
        with mock.patch("time.time", return_value=1700000123.9), \
             mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        backup = f"{path}.corrupt.1700000123"
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(backup))
        with open(backup, encoding="utf-8") as f:
            self.assertEqual(f.read(), corrupt_text)
        self.assertIn("corrupt baseline", err.getvalue())
        self.assertIn(backup, err.getvalue())

    def test_corrupt_baseline_rename_failure_still_returns_empty(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{bad json")

        err = io.StringIO()
        with mock.patch("os.replace", side_effect=OSError(errno.EACCES, "denied")), \
             mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertIn("failed to move", err.getvalue())


class TestBaselineReset(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")
        _init_watchdog_db(self.db_path)
        self.state_path = os.path.join(self.tmpdir.name, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir.name, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir.name, "watchdog_state.json")
        self.reset_path = os.path.join(self.tmpdir.name, "wd_reset")
        self.lte_path = os.path.join(self.tmpdir.name, "lte_state.json")
        self.mib_path = os.path.join(self.tmpdir.name, "mib_obs.json")
        self.paging_path = os.path.join(self.tmpdir.name, "paging_obs.json")
        rf_watchdog.ALERT_T.clear()

    def _patch_paths(self):
        return mock.patch.multiple(
            rf_watchdog,
            DB=self.db_path,
            STATE=self.state_path,
            BASE=self.base_path,
            OUT=self.out_path,
            WD_RESET=self.reset_path,
            LTE_STATE=self.lte_path,
            MIB_OBS=self.mib_path,
            PAGING_OBS=self.paging_path,
            ha_push=mock.MagicMock(),
        )

    def test_reset_clears_alert_t_and_unlinks_after_base_save(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        # Populate cooldown map before reset
        self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertTrue(len(rf_watchdog.ALERT_T) > 0)

        events = []
        orig_atomic = rf_watchdog.atomic_write_json
        orig_unlink = os.unlink

        def recording_atomic(path, obj):
            if path == self.base_path:
                events.append(("write_base", os.path.exists(self.reset_path)))
            elif path == self.out_path:
                events.append(("write_out", os.path.exists(self.reset_path)))
            return orig_atomic(path, obj)

        def recording_unlink(path):
            if path == self.reset_path:
                events.append(("unlink_reset", os.path.exists(self.base_path)))
            return orig_unlink(path)

        old_base = {"bssids": {"00:11:22:33:44:55": {"ssid": "old", "first": 1}}, "ssid_bss": {}}
        old_alerts = [{"ts": "t", "sev": "HIGH", "rule": "EVIL_TWIN", "data": "old"}]

        with self._patch_paths(), \
             mock.patch.object(rf_watchdog, "atomic_write_json", side_effect=recording_atomic), \
             mock.patch("os.unlink", side_effect=recording_unlink):
            new_base, new_alerts, wrote = rf_watchdog.run_cycle(old_base, old_alerts)

        self.assertTrue(wrote)

        self.assertEqual(rf_watchdog.ALERT_T, {})
        # Fresh alert for same key is now allowed immediately
        self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertFalse(os.path.exists(self.reset_path))
        self.assertEqual(new_base["bssids"], {})
        self.assertEqual(new_base["ssid_bss"], {})
        self.assertEqual(new_alerts[0]["rule"], "BASELINE")

        # Verify wd_reset still existed when BASE was written, and BASE existed when wd_reset was unlinked
        self.assertEqual(
            events,
            [
                ("write_out", True),
                ("write_base", True),
                ("unlink_reset", True),
            ],
        )

    def test_reset_flag_preserved_if_base_save_fails(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        orig_atomic = rf_watchdog.atomic_write_json

        def fail_on_base(path, obj):
            if path == self.base_path:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_atomic(path, obj)

        with self._patch_paths(), \
             mock.patch.object(rf_watchdog, "atomic_write_json", side_effect=fail_on_base):
            with self.assertRaises(OSError):
                rf_watchdog.run_cycle({"bssids": {"aa": {}}, "ssid_bss": {}}, [])

        self.assertTrue(os.path.exists(self.reset_path))

    def test_reset_unlink_ignores_file_not_found(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        orig_atomic = rf_watchdog.atomic_write_json

        def remove_flag_during_base_write(path, obj):
            orig_atomic(path, obj)
            if path == self.base_path and os.path.exists(self.reset_path):
                os.unlink(self.reset_path)

        with self._patch_paths(), \
             mock.patch.object(
                 rf_watchdog, "atomic_write_json", side_effect=remove_flag_during_base_write
             ):
            new_base, _, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])

        self.assertTrue(wrote)

        self.assertEqual(new_base["bssids"], {})
        self.assertEqual(new_base["ssid_bss"], {})
        self.assertFalse(os.path.exists(self.reset_path))


class TestNoBareOpenCalls(unittest.TestCase):
    def test_ast_zero_bare_open_calls_in_rf_watchdog(self):
        target_file = os.path.join(DECK_DIR, "rf_watchdog.py")
        with open(target_file, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=target_file)

        # Collect all open(...) calls that appear as context expressions in `with` statements
        with_open_calls = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.With):
                for item in node.items:
                    ctx = item.context_expr
                    if (
                        isinstance(ctx, ast.Call)
                        and isinstance(ctx.func, ast.Name)
                        and ctx.func.id == "open"
                    ):
                        with_open_calls.add(id(ctx))

        bare_opens = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "open"
                and id(node) not in with_open_calls
            ):
                bare_opens.append(node.lineno)

        self.assertEqual(
            bare_opens,
            [],
            f"Found bare open() calls not wrapped in a `with` statement at lines: {bare_opens}",
        )

class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_legacy_list_migration_on_load_and_compacts_disk(self):
        legacy = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "HomeNet", "first": 100.0}},
            "ssid_bss": {
                "HomeNet": [
                    ["aa:bb:cc:dd:ee:01", 2412],
                    ["aa:bb:cc:dd:ee:01", 2437],  # newer frequency should win
                    ["aa:bb:cc:dd:ee:02", 5180],
                    ["bad-only-one"],
                    None,
                    123,
                    ["", 2412],
                    ["aa:bb:cc:dd:ee:03", "not-a-number"],
                    ["aa:bb:cc:dd:ee:04", True],
                ],
                "EmptyNet": [],
                "CorruptNet": "unexpected-string",
                "AlreadyDict": {"11:22:33:44:55:66": 2462},
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(legacy, f)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertEqual(
            base["ssid_bss"]["HomeNet"],
            {"aa:bb:cc:dd:ee:01": 2437, "aa:bb:cc:dd:ee:02": 5180},
        )
        self.assertEqual(base["ssid_bss"]["EmptyNet"], {})
        self.assertEqual(base["ssid_bss"]["CorruptNet"], {})
        self.assertEqual(base["ssid_bss"]["AlreadyDict"], {"11:22:33:44:55:66": 2462})

        # Running a cycle with initial dirty=True writes the compacted file even with empty wifi table.
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=dirty)
        self.assertTrue(wrote)
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(
            persisted["ssid_bss"]["HomeNet"],
            {"aa:bb:cc:dd:ee:01": 2437, "aa:bb:cc:dd:ee:02": 5180},
        )

        # Reloading the already-migrated file should report dirty=False.
        _, dirty_after = rf_watchdog.load_base(self.base_path)
        self.assertFalse(dirty_after)

    def test_repeated_bssid_deduplication_and_channel_change(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "CorpWiFi", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
            ("aa:bb:cc:dd:ee:02", "CorpWiFi", 11, 2462, -55, "WPA2", "Vendor", now_ts, now_ts),
        ])

        base, dirty = rf_watchdog.load_base(self.base_path)
        alerts = []

        # Cycle 1: new BSSIDs -> dirty and written.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertTrue(wrote)
        self.assertEqual(
            base["ssid_bss"]["CorpWiFi"],
            {"aa:bb:cc:dd:ee:01": 2412, "aa:bb:cc:dd:ee:02": 2462},
        )

        # Cycles 2..5: identical rows -> no duplicates, no watchdog.json rewrites.
        for _ in range(4):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(len(base["ssid_bss"]["CorpWiFi"]), 2)

        # Channel change on an existing BSSID -> updates mhz and writes watchdog.json.
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "CorpWiFi", 6, 2437, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["ssid_bss"]["CorpWiFi"]["aa:bb:cc:dd:ee:01"], 2437)
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["ssid_bss"]["CorpWiFi"]["aa:bb:cc:dd:ee:01"], 2437)

    def test_evil_twin_detection(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CafeWiFi", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
            ("aa:00:00:00:00:02", "CafeWiFi", 6, 2437, -48, "WPA2", "V", now_ts, now_ts),  # |2437-2412| == 25 -> EVIL_TWIN
            ("bb:00:00:00:00:01", "FarWiFi", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
            ("bb:00:00:00:00:02", "FarWiFi", 11, 2462, -48, "WPA2", "V", now_ts, now_ts),  # |2462-2412| == 50 -> no alert
            ("cc:00:00:00:00:01", "<hidden>", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
            ("cc:00:00:00:00:02", "<hidden>", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
        ])

        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(evil_alerts[0]["sev"], "HIGH")
        self.assertEqual(evil_alerts[0]["key"], "EVIL_TWIN:CafeWiFi:aa:00:00:00:00:02")
        self.assertIn("aa:00:00:00:00:02@2437 vs aa:00:00:00:00:01@2412", evil_alerts[0]["data"])
        self.assertNotIn("<hidden>", base["ssid_bss"])

    def test_watchlist_cycle1_ts_and_no_per_key_sqlite_queries(self):
        now_ts = time.time()
        self._insert_wifi([
            ("de:ad:be:ef:00:01", "WatchedNet", 1, 2412, -60, "WPA2", "V", now_ts - 3600, now_ts - 10),
            ("de:ad:be:ef:00:02", "WatchedNet", 11, 2462, -60, "WPA2", "V", now_ts - 3600, now_ts - 20),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:01", now_ts - 4000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:02", now_ts - 4000))
        conn.commit()
        conn.close()

        # Pre-seed watch_state with a gap > 1800s so cycle 1 evaluates ts - last_seen immediately.
        base = {
            "bssids": {
                "de:ad:be:ef:00:01": {"ssid": "WatchedNet", "first": now_ts - 3600},
                "de:ad:be:ef:00:02": {"ssid": "WatchedNet", "first": now_ts - 3600},
            },
            "ssid_bss": {
                "WatchedNet": {
                    "de:ad:be:ef:00:01": 2412,
                    "de:ad:be:ef:00:02": 2462,
                }
            },
            "watch_state": {
                "w:de:ad:be:ef:00:01": {"last": now_ts - 2500},
                "w:de:ad:be:ef:00:02": {"last": now_ts - 20},
                "w:stale:key": {"last": now_ts - 5000},
            },
        }

        executed_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(executed_sql.append)
            return c

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracing_connect):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        # Cycle 1 must fire WATCHLIST_SEEN without UnboundLocalError on ts.
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertIn("w:de:ad:be:ef:00:01", wl_alerts[0]["msg"])
        self.assertTrue(wrote)
        self.assertNotIn("w:stale:key", base["watch_state"])
        self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], now_ts - 10, places=3)

        # Verify no per-key SELECT last FROM wifi WHERE bssid=? queries were executed.
        per_key_queries = [q for q in executed_sql if "WHERE bssid" in q or "where bssid" in q]
        self.assertEqual(per_key_queries, [])

        # Next cycle with identical wifi timestamps and watch table should not mark dirty.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

    def test_skips_watchdog_json_writes_on_unchanged_cycles_while_updating_state(self):
        now_ts = time.time()
        self._insert_wifi([
            ("11:22:33:44:55:01", "OpenCafe", 1, 2412, -52, "OPEN", "V", now_ts, now_ts),
        ])
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 101, "tac": 202, "earfcn": 1950, "t": now_ts}]}, f)
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}}, f)
        with open(self.paging_obs_path, "w", encoding="utf-8") as f:
            json.dump({"recs": 10}, f)

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        replaces = []
        orig_replace = os.replace

        def tracked_replace(src, dst):
            replaces.append(dst)
            return orig_replace(src, dst)

        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace):
            # Cycle 1: populates bssids, ssid_bss, cipher_evt, cells, mib, paging_recs -> writes both OUT and BASE.
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.out_path, replaces)
            self.assertIn(self.base_path, replaces)

            # Cycle 2: completely unchanged -> writes OUT only, skips BASE.
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(replaces, [self.out_path])

            # Cycle 3: paging_recs changes -> triggers BASE write and PAGING_SPIKE alert.
            with open(self.paging_obs_path, "w", encoding="utf-8") as f:
                json.dump({"recs": 100}, f)
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "PAGING_SPIKE" for a in alerts))

            # Cycle 4: MIB changes -> triggers CELL_RECONFIG and BASE write.
            with open(self.mib_obs_path, "w", encoding="utf-8") as f:
                json.dump({"last": {"dl_bw": 100, "phich": 1, "part_earfcn": 1950}}, f)
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

            # Cycle 5: wd_reset -> clears baseline and writes BASE.
            with open(self.wd_reset_path, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "BASELINE" for a in alerts))

if __name__ == "__main__":
    unittest.main()
