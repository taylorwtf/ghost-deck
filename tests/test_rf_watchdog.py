#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py ssid_bss deduplication, legacy migration, and dirty-only fsync persistence."""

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


def _init_rf_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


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

        _init_rf_db(self.db_path)

        self._orig_paths = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "_hb": rf_watchdog._hb,
        }
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

        self._ha_patcher = mock.patch.object(rf_watchdog, "ha_push")
        self._ha_patcher.start()

    def tearDown(self):
        self._ha_patcher.stop()
        for attr, val in self._orig_paths.items():
            setattr(rf_watchdog, attr, val)
        rf_watchdog.ALERT_T.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        for bssid, ssid, mhz, rssi, cipher, last in rows:
            conn.execute(
                "INSERT OR REPLACE INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bssid, ssid, 1, mhz, rssi, cipher, "Test", last, last),
            )
        conn.commit()
        conn.close()

    def test_100_cycles_bounded_ssid_bss_and_dirty_only_writes(self):
        now_ts = time.time()
        # 10 unique BSSIDs across 5 SSIDs (2 BSSIDs per SSID, >25 MHz apart to avoid EVIL_TWIN)
        wifi_rows = []
        for s_idx in range(5):
            ssid = f"CorpNet-{s_idx}"
            wifi_rows.append((f"aa:bb:cc:0{s_idx}:00:01", ssid, 2412, -55, "WPA2", now_ts))
            wifi_rows.append((f"aa:bb:cc:0{s_idx}:00:02", ssid, 5180, -60, "WPA2", now_ts))
        self._insert_wifi(wifi_rows)

        base, dirty = rf_watchdog.load_base()
        self.assertFalse(dirty)
        alerts = []

        save_calls = []
        orig_save = rf_watchdog.save_base

        def counting_save(b, path=None):
            save_calls.append(len(save_calls) + 1)
            return orig_save(b, path=path)

        with mock.patch.object(rf_watchdog, "save_base", side_effect=counting_save):
            for i in range(100):
                base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
                dirty = False
                if i == 0:
                    self.assertTrue(wrote)
                else:
                    self.assertFalse(wrote)

        # Must write watchdog.json only on cycle 1
        self.assertEqual(len(save_calls), 1)

        # Total ssid_bss entries must be exactly 10 (1.0x), stored as {bssid: mhz} dicts
        self.assertEqual(len(base["ssid_bss"]), 5)
        total_entries = sum(len(peers) for peers in base["ssid_bss"].values())
        self.assertEqual(total_entries, 10)
        for ssid, peers in base["ssid_bss"].items():
            self.assertIsInstance(peers, dict)
            self.assertEqual(len(peers), 2)

        # Persisted JSON on disk matches
        with open(self.base_path) as f:
            persisted = json.load(f)
        self.assertEqual(persisted["ssid_bss"], base["ssid_bss"])

        # watchdog_state.json schema preserved
        with open(self.out_path) as f:
            out_state = json.load(f)
        self.assertEqual(out_state["watch"], "LIVE")
        self.assertEqual(out_state["baseline_bssids"], 10)
        self.assertIn("EVIL_TWIN", out_state["rules_active"])
        self.assertIn("alerts", out_state)

    def test_legacy_list_migration_dedups_skips_malformed_and_persists_once(self):
        legacy = {
            "bssids": {"aa:00:00:00:00:01": {"ssid": "HomeWiFi", "first": 1000.0}},
            "ssid_bss": {
                "HomeWiFi": [
                    ["aa:00:00:00:00:01", 2412],
                    ["aa:00:00:00:00:01", 2437],  # newer frequency should win
                    ["bad_only_one"],
                    [12345, 2412],
                    ["", 2412],
                    ["aa:00:00:00:00:02", "not-a-mhz"],
                    ["aa:00:00:00:00:03", True],
                    "not-a-pair",
                    ["aa:00:00:00:00:04", 5180],
                ],
                "EmptyLegacy": [],
                "CorruptPeer": "unexpected",
            },
        }
        with open(self.base_path, "w") as f:
            json.dump(legacy, f)

        base, pending_dirty = rf_watchdog.load_base()
        self.assertTrue(pending_dirty)
        self.assertEqual(
            base["ssid_bss"]["HomeWiFi"],
            {"aa:00:00:00:00:01": 2437, "aa:00:00:00:00:04": 5180},
        )
        self.assertEqual(base["ssid_bss"]["EmptyLegacy"], {})
        self.assertEqual(base["ssid_bss"]["CorruptPeer"], {})

        # First cycle persists the migrated baseline once even with empty DB; second cycle does not write
        alerts = []
        with mock.patch.object(rf_watchdog, "save_base", wraps=rf_watchdog.save_base) as spy_save:
            base, alerts, wrote1 = rf_watchdog.run_cycle(base, alerts, dirty=pending_dirty)
            base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote1)
            self.assertFalse(wrote2)
            self.assertEqual(spy_save.call_count, 1)

        # Reloading migrated file reports clean (dirty=False)
        reloaded, reload_dirty = rf_watchdog.load_base()
        self.assertFalse(reload_dirty)
        self.assertEqual(reloaded["ssid_bss"]["HomeWiFi"], {"aa:00:00:00:00:01": 2437, "aa:00:00:00:00:04": 5180})

    def test_evil_twin_detection_and_hidden_ssid_filter(self):
        now_ts = time.time()
        self._insert_wifi([
            ("11:11:11:11:11:01", "CoffeeShop", 2412, -50, "WPA2", now_ts),
            ("11:11:11:11:11:02", "CoffeeShop", 2437, -48, "WPA2", now_ts),  # diff=25 -> EVIL_TWIN
            ("11:11:11:11:11:03", "CoffeeShop", 5180, -60, "WPA2", now_ts),  # diff>25 -> no EVIL_TWIN
            ("22:22:22:22:22:01", "<hidden>", 2412, -55, "WPA2", now_ts),
            ("22:22:22:22:22:02", "<hidden>", 2412, -55, "WPA2", now_ts),    # hidden ignored
            ("33:33:33:33:33:01", "", 2412, -55, "WPA2", now_ts),
            ("33:33:33:33:33:02", "", 2412, -55, "WPA2", now_ts),            # empty ignored
        ])

        base, dirty = rf_watchdog.load_base()
        alerts = []
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertTrue(wrote)

        evil_twins = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_twins), 1)
        self.assertEqual(evil_twins[0]["key"], "EVIL_TWIN:CoffeeShop:11:11:11:11:11:02")
        self.assertNotIn("<hidden>", base["ssid_bss"])
        self.assertNotIn("", base["ssid_bss"])

    def test_channel_switch_updates_in_place_and_marks_dirty(self):
        now_ts = time.time()
        self._insert_wifi([("aa:bb:cc:dd:ee:01", "Office", 2412, -55, "WPA2", now_ts)])
        base, dirty = rf_watchdog.load_base()
        alerts = []

        base, alerts, wrote1 = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertTrue(wrote1)
        self.assertEqual(base["ssid_bss"]["Office"], {"aa:bb:cc:dd:ee:01": 2412})

        # Unchanged cycle -> no write
        base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote2)

        # BSSID switches channel -> updates in place and marks dirty
        self._insert_wifi([("aa:bb:cc:dd:ee:01", "Office", 2462, -55, "WPA2", now_ts + 10)])
        base, alerts, wrote3 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote3)
        self.assertEqual(base["ssid_bss"]["Office"], {"aa:bb:cc:dd:ee:01": 2462})
        self.assertEqual(len(base["ssid_bss"]["Office"]), 1)

        with open(self.base_path) as f:
            persisted = json.load(f)
        self.assertEqual(persisted["ssid_bss"]["Office"], {"aa:bb:cc:dd:ee:01": 2462})

    def test_wd_reset_clears_base_and_marks_dirty(self):
        now_ts = time.time()
        self._insert_wifi([("aa:bb:cc:dd:ee:01", "Office", 2412, -55, "WPA2", now_ts)])
        base, dirty = rf_watchdog.load_base()
        alerts = []
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=dirty)

        # Clear wifi table and trigger wd_reset
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM wifi")
        conn.commit()
        conn.close()
        with open(self.wd_reset_path, "w") as f:
            f.write("1")

        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertEqual(alerts[0]["rule"], "BASELINE")

    def test_other_baseline_mutations_dirty_tracking(self):
        now_ts = time.time()
        self._insert_wifi([("aa:bb:cc:dd:ee:01", "OpenNet", 2412, -55, "OPEN", now_ts)])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:01", now_ts))
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w") as f:
            json.dump({"cells": [{"pci": 101, "tac": 202, "earfcn": 1850, "t": now_ts}]}, f)
        with open(self.mib_obs_path, "w") as f:
            json.dump({"last": {"dl_bw": 100, "phich": "normal", "part_earfcn": 1850}}, f)
        with open(self.paging_obs_path, "w") as f:
            json.dump({"recs": 5}, f)

        base, dirty = rf_watchdog.load_base()
        alerts = []

        # Cycle 1 populates watch_state, bssids, ssid_bss, cipher_evt, cells, mib, paging_recs
        base, alerts, wrote1 = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertTrue(wrote1)
        self.assertIn("watch_state", base)
        self.assertIn("cipher_evt", base)
        self.assertIn("cells", base)
        self.assertIn("mib", base)
        self.assertEqual(base["paging_recs"], 5)

        # Cycle 2 with identical inputs does not write
        base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote2)

        # Changing paging_recs marks dirty
        with open(self.paging_obs_path, "w") as f:
            json.dump({"recs": 30}, f)
        base, alerts, wrote3 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote3)
        self.assertEqual(base["paging_recs"], 30)
        self.assertTrue(any(a.get("rule") == "PAGING_SPIKE" for a in alerts))

        # Changing MIB marks dirty
        with open(self.mib_obs_path, "w") as f:
            json.dump({"last": {"dl_bw": 50, "phich": "normal", "part_earfcn": 1850}}, f)
        base, alerts, wrote4 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote4)
        self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

        # Subsequent unchanged cycle does not write
        base, alerts, wrote5 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote5)

    def test_save_base_flushes_fsyncs_before_atomic_replace(self):
        call_order = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def tracked_fsync(fd):
            call_order.append("fsync")
            return orig_fsync(fd)

        def tracked_replace(src, dst):
            call_order.append("replace")
            return orig_replace(src, dst)

        payload = {"bssids": {"aa:bb": {"ssid": "Net", "first": 1}}, "ssid_bss": {"Net": {"aa:bb": 2412}}}
        with mock.patch("os.fsync", side_effect=tracked_fsync), \
             mock.patch("os.replace", side_effect=tracked_replace):
            rf_watchdog.save_base(payload, path=self.base_path)

        self.assertEqual(call_order, ["fsync", "replace"])
        with open(self.base_path) as f:
            self.assertEqual(json.load(f), payload)
        self.assertFalse(os.path.exists(self.base_path + ".tmp"))


if __name__ == "__main__":
    unittest.main()
