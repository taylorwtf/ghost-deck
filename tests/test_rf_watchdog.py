#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py deduplication, migration, watchlist fix, and dirty-gated writes."""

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

    def _cipher_events(self):
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT src, kind, data FROM events WHERE kind LIKE 'CIPHER_%' ORDER BY rowid"
        ).fetchall()
        conn.close()
        return rows

    def test_classify_wifi_cipher_cases(self):
        cases = [
            # Unknown / fallback / empty / non-string
            (None, "UNKNOWN"),
            ("", "UNKNOWN"),
            ("   ", "UNKNOWN"),
            ("?", "UNKNOWN"),
            (" ? ", "UNKNOWN"),
            (123, "UNKNOWN"),
            ([], "UNKNOWN"),
            ("[]", "UNKNOWN"),
            ("[ ]", "UNKNOWN"),
            ("garbage", "UNKNOWN"),
            ("[WAPI-PSK][ESS]", "UNKNOWN"),
            ("[ESS]garbage", "UNKNOWN"),
            ("][ESS][", "UNKNOWN"),
            ("[WPA", "UNKNOWN"),
            # Open networks (Android ScanResult, wpa_supplicant flags, legacy literal)
            ("[ESS]", "OPEN"),
            ("[IBSS]", "OPEN"),
            ("[ESS][WPS]", "OPEN"),
            ("[WPS][ESS]", "OPEN"),
            ("[ESS][UTF-8]", "OPEN"),
            ("[ESS][P2P]", "OPEN"),
            ("[ESS][WPS-PBC][UTF-8][P2P]", "OPEN"),
            ("  [ess]  ", "OPEN"),
            ("OPEN", "OPEN"),
            (" open ", "OPEN"),
            ("[OPEN][ESS]", "OPEN"),
            ("[ESS", "OPEN"),
            # Legacy WEP
            ("[WEP][ESS]", "WEP"),
            ("[WEP][IBSS]", "WEP"),
            ("[WEP-40][ESS]", "WEP"),
            ("[wep][ess]", "WEP"),
            ("WEP", "WEP"),
            ("[WEP", "WEP"),
            # Legacy WPA-PSK / WPA1 without WPA2/RSN/SAE
            ("[WPA-PSK-TKIP][ESS]", "WPA-PSK"),
            ("[WPA-PSK-CCMP][ESS]", "WPA-PSK"),
            ("[WPA-PSK-TKIP+CCMP][ESS]", "WPA-PSK"),
            ("[WPA-NONE-TKIP][IBSS]", "WPA-PSK"),
            ("[WPA-EAP-TKIP][ESS]", "WPA-PSK"),
            ("[wpa-psk-tkip][ess]", "WPA-PSK"),
            ("WPA-PSK", "WPA-PSK"),
            ("[WPA-PSK-TK", "WPA-PSK"),
            # Strong / modern / transition-mode networks
            ("[WPA2-PSK-CCMP][ESS]", "STRONG"),
            ("[WPA2-PSK-CCMP][RSN-PSK-CCMP][ESS]", "STRONG"),
            ("[WPA3-SAE-CCMP][ESS]", "STRONG"),
            ("[RSN-SAE-CCMP][ESS]", "STRONG"),
            ("[RSN-OWE-CCMP][ESS]", "STRONG"),
            ("[OWE][ESS]", "STRONG"),
            ("[WPA-PSK-CCMP][WPA2-PSK-CCMP][ESS]", "STRONG"),
            ("[WPA-PSK-TKIP+CCMP][WPA2-PSK-TKIP+CCMP][ESS]", "STRONG"),
            ("[WPA2-EAP-CCMP][ESS]", "STRONG"),
            ("[WPA2-EAP/SHA1-CCMP][RSN-EAP/SHA1-CCMP][ESS]", "STRONG"),
            ("[WPA-EAP-CCMP][ESS]", "STRONG"),
            ("[EAP-GCMP][ESS]", "STRONG"),
            ("[wpa2-psk-ccmp][ess]", "STRONG"),
            ("WPA2", "STRONG"),
            ("WPA3", "STRONG"),
            ("RSN", "STRONG"),
            ("SAE", "STRONG"),
            ("OWE", "STRONG"),
            ("[WPA2-PSK", "STRONG"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(rf_watchdog.classify_wifi_cipher(raw), expected)

    def test_run_cycle_classifies_capabilities_and_deduplicates_daily(self):
        day1_ts = 1700000000.0
        day2_ts = day1_ts + 86400.0
        self._insert_wifi([
            ("aa:11:22:33:44:01", "CoffeeOpen", 1, 2412, -55, "[ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:02", "AdHocOpen", 6, 2437, -60, "[IBSS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:03", "LegacyWpa", 11, 2462, -62, "[WPA-PSK-TKIP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:04", "OldWep", 1, 2412, -65, "[WEP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:05", "StrongWpa2", 36, 5180, -50, "[WPA2-PSK-CCMP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:06", "StrongRsn", 40, 5200, -52, "[WPA2-PSK-CCMP][RSN-PSK-CCMP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:07", "StrongWpa3", 44, 5220, -48, "[WPA3-SAE-CCMP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:08", "TransitionNet", 48, 5240, -54, "[WPA-PSK-CCMP][WPA2-PSK-CCMP][ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:09", "FallbackUnknown", 1, 2412, -70, "?", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:0a", "EmptyCipher", 6, 2437, -72, "", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:0b", "NullCipher", 11, 2462, -73, None, "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:0c", "<hidden>", 1, 2412, -66, "[ESS]", "V", day1_ts, day1_ts),
            ("aa:11:22:33:44:0d", "", 6, 2437, -68, "[WEP][ESS]", "V", day1_ts, day1_ts),
        ])

        base = {"bssids": {}, "ssid_bss": {}, "cipher_evt": None}
        alerts = []

        with mock.patch("rf_watchdog.time.time", return_value=day1_ts):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            expected_day1 = [
                ("watchdog", "CIPHER_OPEN", "CoffeeOpen aa:11:22:33:44:01"),
                ("watchdog", "CIPHER_OPEN", "AdHocOpen aa:11:22:33:44:02"),
                ("watchdog", "CIPHER_WPA-PSK", "LegacyWpa aa:11:22:33:44:03"),
                ("watchdog", "CIPHER_WEP", "OldWep aa:11:22:33:44:04"),
            ]
            self.assertEqual(self._cipher_events(), expected_day1)
            self.assertEqual(
                set(base["cipher_evt"].keys()),
                {
                    "aa:11:22:33:44:01|OPEN",
                    "aa:11:22:33:44:02|OPEN",
                    "aa:11:22:33:44:03|WPA-PSK",
                    "aa:11:22:33:44:04|WEP",
                },
            )

            # Second cycle on same day must deduplicate all cipher events and not mark dirty.
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(self._cipher_events(), expected_day1)

        # Next day should emit once again per insecure BSSID.
        with mock.patch("rf_watchdog.time.time", return_value=day2_ts):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertEqual(len(self._cipher_events()), 8)


if __name__ == "__main__":
    unittest.main()
