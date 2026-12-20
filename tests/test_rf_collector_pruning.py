#!/usr/bin/env python3
"""Unit tests for rssi_hist retention pruning in deck/rf_collector.py."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class TestRfCollectorPruning(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_prune_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.oui_path = os.path.join(self.tmpdir, "oui.txt")
        with open(self.oui_path, "w", encoding="utf-8") as fh:
            fh.write("AA-BB-CC\t(hex)\tTestVendor\n")

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_oui = rf_collector.OUI
        self._orig_hist_t = dict(rf_collector.HIST_T)

        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.OUI = self.oui_path
        rf_collector.HIST_T.clear()

        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector.OUI = self._orig_oui
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_schema_unchanged(self):
        cols = [(r[1], r[2]) for r in self.db.execute("PRAGMA table_info(rssi_hist)")]
        self.assertEqual(cols, [("key", "TEXT"), ("ts", "REAL"), ("v", "REAL")])

    def test_seven_day_cutoff_accuracy(self):
        now = 1_750_000_000.0
        cutoff = now - rf_collector.RETENTION_S
        rows = [
            ("w:old1", cutoff - 86400, -70.0),
            ("w:old2", cutoff - 0.001, -71.0),
            ("w:exact", cutoff, -65.0),
            ("w:recent", cutoff + 0.001, -64.0),
            ("w:now", now, -60.0),
        ]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rows)
        self.db.commit()

        deleted = rf_collector.prune_rssi_hist(self.db, now)
        self.assertEqual(deleted, 2)

        remaining = [r[0] for r in self.db.execute("SELECT key FROM rssi_hist ORDER BY ts")]
        self.assertEqual(remaining, ["w:exact", "w:recent", "w:now"])

    def test_skips_pruning_before_clock_sync(self):
        rows = [
            ("w:a", 10.0, -70.0),
            ("w:b", 1000.0, -65.0),
        ]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rows)
        self.db.commit()

        deleted = rf_collector.prune_rssi_hist(self.db, rf_collector.RETENTION_S - 1)
        self.assertEqual(deleted, 0)
        count = self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        self.assertEqual(count, 2)

    def test_multi_batch_deletion_and_batch_cap(self):
        now = 1_750_000_000.0
        old_ts = now - rf_collector.RETENTION_S - 3600
        fresh_ts = now - 60

        expired = [(f"w:old:{i}", old_ts - i, -80.0) for i in range(25)]
        fresh = [(f"w:new:{i}", fresh_ts + i, -55.0) for i in range(4)]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", expired + fresh)
        self.db.commit()

        # First call capped at 3 batches * 5 rows = 15 rows deleted
        deleted_1 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_1, 15)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 14)

        # Second call clears the remaining 10 expired rows
        deleted_2 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_2, 10)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 4)

        # Third call is a no-op
        deleted_3 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_3, 0)

    def test_wal_checkpoint_operational_error_is_caught(self):
        now = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:old", now - rf_collector.RETENTION_S - 10, -70.0))
        self.db.commit()

        class _BusyCheckpointDB:
            def __init__(self, inner):
                self._inner = inner
                self.checkpoint_called = False

            def execute(self, sql, *args):
                if "wal_checkpoint" in sql:
                    self.checkpoint_called = True
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args)

            def commit(self):
                return self._inner.commit()

        wrapped = _BusyCheckpointDB(self.db)
        deleted = rf_collector.prune_rssi_hist(wrapped, now)
        self.assertEqual(deleted, 1)
        self.assertTrue(wrapped.checkpoint_called)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

    def test_wifi_poll_dumpsys_does_not_prune_directly(self):
        now = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:expired", now - rf_collector.RETENTION_S - 100, -75.0))
        self.db.commit()

        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value="ERR unreachable"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=[("aa:bb:cc:11:22:33", 2437, -62, "TestNet")]), \
             mock.patch.object(rf_collector.time, "time", return_value=now):
            rf_collector.wifi_poll(self.db, {"AABBCC": "TestVendor"}, st)

        # Dead pruning logic in wifi_poll must be gone; expired row still present until main() prunes
        remaining = self.db.execute("SELECT COUNT(*) FROM rssi_hist WHERE key='w:expired'").fetchone()[0]
        self.assertEqual(remaining, 1)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")

    def _run_main_cycles(self, wpa_return, dumpsys_return, monotonic_values, now):
        """Run rf_collector.main() for len(monotonic_values)//2-ish cycles and return written deck_state.json."""
        self.db.close()

        mono_iter = iter(monotonic_values)
        cycles_done = 0
        max_cycles = 2

        def _fake_sleep(_sec):
            nonlocal cycles_done
            cycles_done += 1
            if cycles_done >= max_cycles:
                raise _StopLoop()

        def _fake_monotonic():
            return next(mono_iter)

        def _fake_wpa(cmd):
            if cmd == "SCAN_RESULTS":
                return wpa_return
            return "OK"

        with mock.patch.object(rf_collector, "ensure_socks_mount"), \
             mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_return), \
             mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})), \
             mock.patch.object(rf_collector, "lte_poll", side_effect=lambda db, st: st.update({"lte": "UNAVAILABLE", "lte_cells": []})), \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "time", return_value=now), \
             mock.patch.object(rf_collector.time, "monotonic", side_effect=_fake_monotonic), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        with open(self.out_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_main_prunes_on_wpa_ctrl_path_and_preserves_deck_state(self):
        now = 1_750_000_000.0
        # Pre-seed an existing wifi entry (so wifi_poll inserts into rssi_hist) and an expired rssi_hist row
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:11:22:33", "CorpWiFi", 6, 2437, -60, "[WPA2]", "TestVendor", now - 120, now - 120),
        )
        self.db.execute(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            ("w:expired", now - rf_collector.RETENTION_S - 500, -80.0),
        )
        self.db.commit()

        scan_output = "bssid / frequency / signal level / flags / ssid\naa:bb:cc:11:22:33\t2437\t0\t-58\t[WPA2] CorpWiFi\n"
        # Cycle 1: wifi_poll(4000.0), prune check(4000.0 >= 3600), HIST_T evict(4000.5), last_prune(4001.0).
        # Cycle 2: wifi_poll(4016.0), prune check(4016.0 - 4001.0 = 15 < 3600 -> skips prune).
        state = self._run_main_cycles(
            wpa_return=scan_output,
            dumpsys_return=[],
            monotonic_values=[4000.0, 4000.0, 4000.5, 4001.0, 4016.0, 4016.0],
            now=now,
        )

        conn = sqlite3.connect(self.db_path)
        try:
            keys = [r[0] for r in conn.execute("SELECT key FROM rssi_hist")]
        finally:
            conn.close()

        self.assertNotIn("w:expired", keys)
        self.assertIn("w:aa:bb:cc:11:22:33", keys)
        self.assertEqual(
            set(state.keys()),
            {"ts", "wifi", "wifi_networks", "wifi_5ghz_seen", "rtl_sdr", "sdcard", "lte", "lte_cells", "ble", "gnss"},
        )
        self.assertNotIn("cycles", state)

    def test_main_prunes_on_dumpsys_path_and_preserves_deck_state(self):
        now = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:44:55:66", "FallbackWiFi", 36, 5180, -65, "?", "TestVendor", now - 120, now - 120),
        )
        self.db.execute(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            ("w:expired", now - rf_collector.RETENTION_S - 500, -82.0),
        )
        self.db.commit()

        state = self._run_main_cycles(
            wpa_return="ERR no socket",
            dumpsys_return=[("aa:bb:cc:44:55:66", 5180, -63, "FallbackWiFi")],
            monotonic_values=[4000.0, 4000.0, 4000.5, 4001.0, 4016.0, 4016.0],
            now=now,
        )

        conn = sqlite3.connect(self.db_path)
        try:
            keys = [r[0] for r in conn.execute("SELECT key FROM rssi_hist")]
        finally:
            conn.close()

        self.assertNotIn("w:expired", keys)
        self.assertIn("w:aa:bb:cc:44:55:66", keys)
        self.assertEqual(
            set(state.keys()),
            {"ts", "wifi", "wifi_networks", "wifi_src", "rtl_sdr", "sdcard", "lte", "lte_cells", "ble", "gnss"},
        )
        self.assertEqual(state["wifi_src"], "dumpsys")
        self.assertNotIn("cycles", state)

    def test_hist_add_boot_time_monotonic_under_60_writes_immediately_and_throttles(self):
        wall_t0 = 1_750_000_000.0
        # Right after boot: time.monotonic() < 60 must still accept first sighting
        rf_collector.hist_add(self.db, "w:boot", -62.0, wall_t0, mono=5.0)
        # Within 60s monotonic window -> throttled
        rf_collector.hist_add(self.db, "w:boot", -58.0, wall_t0 + 30.0, mono=35.0)
        # At >= 60s monotonic delta -> accepted
        rf_collector.hist_add(self.db, "w:boot", -55.0, wall_t0 + 60.0, mono=65.0)
        self.db.commit()

        rows = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key='w:boot' ORDER BY rowid"
        ).fetchall()
        self.assertEqual(
            rows,
            [
                ("w:boot", wall_t0, -62.0),
                ("w:boot", wall_t0 + 60.0, -55.0),
            ],
        )
        self.assertEqual(rf_collector.HIST_T["w:boot"], 65.0)

    def test_hist_add_survives_backward_wall_clock_jump(self):
        wall_before_ntp = 1_750_000_000.0
        wall_after_backward_jump = 1_749_990_000.0

        rf_collector.hist_add(self.db, "w:ntp", -64.0, wall_before_ntp, mono=100.0)
        # Wall clock jumped backward by 10,000s, but monotonic advanced by 60s
        rf_collector.hist_add(self.db, "w:ntp", -59.0, wall_after_backward_jump, mono=160.0)
        self.db.commit()

        rows = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key='w:ntp' ORDER BY rowid"
        ).fetchall()
        self.assertEqual(
            rows,
            [
                ("w:ntp", wall_before_ntp, -64.0),
                ("w:ntp", wall_after_backward_jump, -59.0),
            ],
        )

    def test_hist_add_caps_hist_t_size_by_evicting_stale_and_oldest_keys(self):
        now = 1_750_000_000.0
        with mock.patch.object(rf_collector, "HIST_T_MAX_KEYS", 3):
            rf_collector.hist_add(self.db, "w:k1", -70.0, now, mono=10.0)
            rf_collector.hist_add(self.db, "w:k2", -71.0, now, mono=20.0)
            rf_collector.hist_add(self.db, "w:k3", -72.0, now, mono=30.0)
            self.assertEqual(set(rf_collector.HIST_T.keys()), {"w:k1", "w:k2", "w:k3"})

            # Adding a 4th key exceeds cap=3 -> oldest (w:k1) is evicted
            rf_collector.hist_add(self.db, "w:k4", -73.0, now, mono=40.0)
            self.assertEqual(len(rf_collector.HIST_T), 3)
            self.assertNotIn("w:k1", rf_collector.HIST_T)
            self.assertEqual(set(rf_collector.HIST_T.keys()), {"w:k2", "w:k3", "w:k4"})

            # Later, after TTL passes for k2/k3/k4, adding k5 evicts all stale keys
            later = 40.0 + rf_collector.HIST_T_TTL_S + 1.0
            rf_collector.hist_add(self.db, "w:k5", -60.0, now + 4000.0, mono=later)
            self.assertEqual(set(rf_collector.HIST_T.keys()), {"w:k5"})


if __name__ == "__main__":
    unittest.main()
