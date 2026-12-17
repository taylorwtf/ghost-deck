#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py alert rules, cooldowns, and baseline reset."""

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


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_rf_watchdog_")
        self._orig = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ALERT_T": dict(rf_watchdog.ALERT_T),
            "_hb": rf_watchdog._hb,
        }
        rf_watchdog.DB = os.path.join(self.tmpdir, "rf.db")
        rf_watchdog.STATE = os.path.join(self.tmpdir, "deck_state.json")
        rf_watchdog.BASE = os.path.join(self.tmpdir, "watchdog.json")
        rf_watchdog.OUT = os.path.join(self.tmpdir, "watchdog_state.json")
        rf_watchdog.WD_RESET = os.path.join(self.tmpdir, "wd_reset")
        rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_watchdog.MIB_OBS = os.path.join(self.tmpdir, "mib_obs.json")
        rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "paging_obs.json")
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._hb = 0

        conn = sqlite3.connect(rf_watchdog.DB)
        conn.executescript(
            """
            CREATE TABLE wifi(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT,
                              cipher TEXT, vendor TEXT, first REAL, last REAL);
            CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT);
            CREATE TABLE watch(key TEXT PRIMARY KEY, ts REAL);
            """
        )
        conn.commit()
        conn.close()

        self._ha_patcher = mock.patch.object(rf_watchdog, "ha_push")
        self.mock_ha_push = self._ha_patcher.start()

    def tearDown(self):
        self._ha_patcher.stop()
        for k, v in self._orig.items():
            if k == "ALERT_T":
                rf_watchdog.ALERT_T.clear()
                rf_watchdog.ALERT_T.update(v)
            else:
                setattr(rf_watchdog, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, bssid, ssid, mhz, rssi, cipher, last=None):
        ts = time.time() if last is None else last
        conn = sqlite3.connect(rf_watchdog.DB)
        conn.execute(
            "INSERT OR REPLACE INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            (bssid, ssid, 6, mhz, rssi, cipher, "", ts, ts),
        )
        conn.commit()
        conn.close()

    def _get_events(self):
        conn = sqlite3.connect(rf_watchdog.DB)
        rows = conn.execute("SELECT src, kind, data FROM events").fetchall()
        conn.close()
        return rows

    def test_fresh_cooldown_rules(self):
        with mock.patch.object(rf_watchdog.time, "time", return_value=1000.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "k1", cool=900))
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "k1", cool=900))
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "k2", cool=900))
        with mock.patch.object(rf_watchdog.time, "time", return_value=1901.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "k1", cool=900))

    def test_new_bssid_and_flood_cap(self):
        for i in range(12):
            self._insert_wifi(f"aa:bb:cc:00:00:{i:02x}", f"Net{i}", 2412, -50, "WPA2")

        base, alerts = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])
        nb_alerts = [a for a in alerts if a["rule"] == "NEW_BSSID"]
        self.assertEqual(len(nb_alerts), 10)
        self.assertEqual(len(base["bssids"]), 12)
        nb_events = [e for e in self._get_events() if e[1] == "NEW_BSSID"]
        self.assertEqual(len(nb_events), 12)

    def test_evil_twin_and_cipher_rules(self):
        self._insert_wifi("aa:00:00:00:00:01", "CorpNet", 2437, -50, "OPEN")
        self._insert_wifi("aa:00:00:00:00:02", "CorpNet", 2442, -55, "WPA-PSK")
        self._insert_wifi("aa:00:00:00:00:03", "CorpNet", 5180, -60, "?")  # >25MHz away -> not evil twin
        self._insert_wifi("aa:00:00:00:00:04", "<hidden>", 2437, -65, "OPEN")  # hidden ignored

        base, alerts = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])
        et_alerts = [a for a in alerts if a["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(et_alerts), 1)
        self.assertEqual(et_alerts[0]["sev"], "HIGH")
        self.assertIn("aa:00:00:00:00:02", et_alerts[0]["key"])

        cipher_kinds = sorted(e[1] for e in self._get_events() if e[1].startswith("CIPHER_"))
        self.assertEqual(cipher_kinds, ["CIPHER_?", "CIPHER_OPEN", "CIPHER_WPA-PSK"])

        # Second cycle same day does not duplicate CIPHER_* events
        base, alerts = rf_watchdog.run_cycle(base, alerts)
        cipher_kinds_2 = sorted(e[1] for e in self._get_events() if e[1].startswith("CIPHER_"))
        self.assertEqual(cipher_kinds_2, ["CIPHER_?", "CIPHER_OPEN", "CIPHER_WPA-PSK"])

    def test_watchlist_seen_and_pruning(self):
        now_ts = time.time()
        self._insert_wifi("11:22:33:44:55:66", "Target", 2412, -50, "WPA2", last=now_ts - 10)
        conn = sqlite3.connect(rf_watchdog.DB)
        conn.execute("INSERT INTO watch VALUES(?,?)", ("w:11:22:33:44:55:66", now_ts - 5000))
        conn.commit()
        conn.close()

        base = {
            "bssids": {"11:22:33:44:55:66": {"ssid": "Target", "first": now_ts - 5000}},
            "ssid_bss": {},
            "watch_state": {
                "w:11:22:33:44:55:66": {"last": now_ts - 3600},
                "w:ff:ff:ff:ff:ff:ff": {"last": now_ts - 100},  # stale unwatched entry
            },
        }
        base, alerts = rf_watchdog.run_cycle(base, [])
        wl_alerts = [a for a in alerts if a["rule"] == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["sev"], "HIGH")
        self.assertNotIn("w:ff:ff:ff:ff:ff:ff", base["watch_state"])
        wl_events = [e for e in self._get_events() if e[1] == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_events), 1)

    def test_lte_new_cell_mib_reconfig_and_paging_spike(self):
        with open(rf_watchdog.LTE_STATE, "w", encoding="utf-8") as fh:
            json.dump({"cells": [{"pci": 120, "tac": 4096, "earfcn": 2100}]}, fh)
        with open(rf_watchdog.MIB_OBS, "w", encoding="utf-8") as fh:
            json.dump({"last": {"dl_bw": "n50", "phich": "half", "part_earfcn": "1"}}, fh)
        with open(rf_watchdog.PAGING_OBS, "w", encoding="utf-8") as fh:
            json.dump({"recs": 10}, fh)

        base, alerts = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])
        rules = [a["rule"] for a in alerts]
        self.assertIn("NEW_CELL", rules)
        self.assertIn("MIB_BASELINE", rules)
        self.assertNotIn("PAGING_SPIKE", rules)

        with open(rf_watchdog.OUT, encoding="utf-8") as fh:
            out = json.load(fh)
        self.assertIn("LTE:CELLWATCH_ACTIVE", out["rules_active"])

        # Change MIB fingerprint and spike paging > 5x baseline
        with open(rf_watchdog.MIB_OBS, "w", encoding="utf-8") as fh:
            json.dump({"last": {"dl_bw": "n100", "phich": "oneSixth", "part_earfcn": "2"}}, fh)
        with open(rf_watchdog.PAGING_OBS, "w", encoding="utf-8") as fh:
            json.dump({"recs": 60}, fh)

        base, alerts = rf_watchdog.run_cycle(base, alerts)
        rules2 = [a["rule"] for a in alerts]
        self.assertIn("CELL_RECONFIG", rules2)
        self.assertIn("PAGING_SPIKE", rules2)
        reconfig_events = [e for e in self._get_events() if e[1] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfig_events), 1)

    def test_wd_reset_clears_baseline_and_unlinks_flag(self):
        with open(rf_watchdog.WD_RESET, "w", encoding="utf-8") as fh:
            fh.write("1")
        old_base = {"bssids": {"aa:bb:cc:dd:ee:ff": {"ssid": "Old", "first": 1}}, "ssid_bss": {}}
        old_alerts = [{"ts": "t", "sev": "INFO", "rule": "NEW_BSSID", "data": "old"}]

        base, alerts = rf_watchdog.run_cycle(old_base, old_alerts)
        self.assertFalse(os.path.exists(rf_watchdog.WD_RESET))
        self.assertEqual(base["bssids"], {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["rule"], "BASELINE")


if __name__ == "__main__":
    unittest.main()
