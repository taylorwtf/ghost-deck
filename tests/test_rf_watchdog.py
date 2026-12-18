#!/usr/bin/env python3
"""Unit tests for ssid_bss deduplication and startup migration in deck/rf_watchdog.py."""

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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


class _StopWatchdogLoop(Exception):
    """Sentinel exception to break out of rf_watchdog.main() after one cycle."""


def _init_rf_db(db_path, wifi_rows):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    for bssid, ssid, mhz, rssi, cipher, last in wifi_rows:
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, ssid, 1, mhz, rssi, cipher, "", last, last),
        )
    conn.commit()
    conn.close()


class TestNormalizeSsidBss(unittest.TestCase):
    def test_legacy_list_deduplicated_keeping_latest_mhz(self):
        raw = {
            "CorpWiFi": [
                ["aa:bb:cc:dd:ee:01", 2412],
                ["aa:bb:cc:dd:ee:02", 2437],
                ["aa:bb:cc:dd:ee:01", 2462],
                ["aa:bb:cc:dd:ee:02", 2437],
            ]
        }
        result = rf_watchdog.normalize_ssid_bss(raw)
        self.assertEqual(
            result,
            {
                "CorpWiFi": {
                    "aa:bb:cc:dd:ee:01": 2462,
                    "aa:bb:cc:dd:ee:02": 2437,
                }
            },
        )

    def test_already_migrated_dict_preserved(self):
        raw = {
            "HomeNet": {"11:22:33:44:55:66": 5180, "11:22:33:44:55:77": 5200},
            "GuestNet": {"aa:aa:aa:aa:aa:aa": 2412},
        }
        self.assertEqual(rf_watchdog.normalize_ssid_bss(raw), raw)

    def test_mixed_legacy_and_migrated_with_malformed_entries(self):
        raw = {
            "LegacyNet": [
                ["00:11:22:33:44:01", 2412],
                "not-a-pair",
                ["only-one-element"],
                ["00:11:22:33:44:02", 2437, "extra"],
                [12345, 2412],
                ["", 2412],
                ["00:11:22:33:44:03", "bad-mhz"],
                ["00:11:22:33:44:04", True],
                ["00:11:22:33:44:05", None],
                ["00:11:22:33:44:01", 2462],
            ],
            "DictNet": {
                "aa:bb:cc:00:00:01": 5180,
                "": 5200,
                "aa:bb:cc:00:00:02": "bad",
                "aa:bb:cc:00:00:03": False,
                "aa:bb:cc:00:00:04": None,
            },
            "AllMalformed": ["bad", ["short"], None, 42],
            "WrongType": "not-a-list-or-dict",
            "": [["aa:bb:cc:dd:ee:ff", 2412]],
        }
        result = rf_watchdog.normalize_ssid_bss(raw)
        self.assertEqual(
            result,
            {
                "LegacyNet": {
                    "00:11:22:33:44:01": 2462,
                    "00:11:22:33:44:05": None,
                },
                "DictNet": {
                    "aa:bb:cc:00:00:01": 5180,
                    "aa:bb:cc:00:00:04": None,
                },
            },
        )

    def test_missing_null_or_non_dict_returns_empty_dict(self):
        for bad in (None, [], "invalid", 123, True):
            self.assertEqual(rf_watchdog.normalize_ssid_bss(bad), {})


class TestCheckAndUpdateSsidBss(unittest.TestCase):
    def setUp(self):
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        rf_watchdog.ALERT_T.clear()

    def test_repeated_cycles_with_static_aps_stay_bounded(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        static_aps = [
            (f"aa:bb:cc:dd:00:{i:02x}", f"SSID_{i}", 2412 + (i % 3) * 25)
            for i in range(20)
        ]

        for _ in range(100):
            for bssid, ssid, mhz in static_aps:
                rf_watchdog.check_and_update_ssid_bss(base, alerts, ssid, bssid, mhz)

        total_entries = sum(len(peers) for peers in base["ssid_bss"].values())
        self.assertEqual(total_entries, 20)
        self.assertEqual(len(base["ssid_bss"]), 20)
        self.assertEqual(alerts, [])
        serialized = json.dumps(base)
        self.assertLess(len(serialized), 2048)

    def test_channel_change_updates_mhz_in_place(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        rf_watchdog.check_and_update_ssid_bss(base, alerts, "OfficeWiFi", "aa:bb:cc:dd:ee:01", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "OfficeWiFi", "aa:bb:cc:dd:ee:01", 2462)

        self.assertEqual(base["ssid_bss"], {"OfficeWiFi": {"aa:bb:cc:dd:ee:01": 2462}})
        self.assertEqual(alerts, [])

    def test_hidden_and_empty_ssids_are_skipped(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        rf_watchdog.check_and_update_ssid_bss(base, alerts, "<hidden>", "aa:bb:cc:dd:ee:01", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "<hidden>", "aa:bb:cc:dd:ee:02", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "", "aa:bb:cc:dd:ee:03", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, None, "aa:bb:cc:dd:ee:04", 2412)

        self.assertEqual(base["ssid_bss"], {})
        self.assertEqual(alerts, [])

    def test_evil_twin_triggers_for_distinct_nearby_bssid(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        rf_watchdog.check_and_update_ssid_bss(base, alerts, "CafeWiFi", "aa:bb:cc:dd:ee:01", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "CafeWiFi", "aa:bb:cc:dd:ee:02", 2437)

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["rule"], "EVIL_TWIN")
        self.assertEqual(alerts[0]["sev"], "HIGH")
        self.assertEqual(alerts[0]["key"], "EVIL_TWIN:CafeWiFi:aa:bb:cc:dd:ee:02")
        self.assertEqual(
            base["ssid_bss"]["CafeWiFi"],
            {"aa:bb:cc:dd:ee:01": 2412, "aa:bb:cc:dd:ee:02": 2437},
        )

    def test_evil_twin_does_not_trigger_when_frequency_far_apart(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        rf_watchdog.check_and_update_ssid_bss(base, alerts, "DualBand", "aa:bb:cc:dd:ee:01", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "DualBand", "aa:bb:cc:dd:ee:02", 5180)

        self.assertEqual(alerts, [])
        self.assertEqual(
            base["ssid_bss"]["DualBand"],
            {"aa:bb:cc:dd:ee:01": 2412, "aa:bb:cc:dd:ee:02": 5180},
        )

    def test_none_frequency_does_not_crash(self):
        base = {"bssids": {}, "ssid_bss": {"FragileNet": {"aa:bb:cc:dd:ee:01": None}}}
        alerts = []

        rf_watchdog.check_and_update_ssid_bss(base, alerts, "FragileNet", "aa:bb:cc:dd:ee:02", 2412)
        rf_watchdog.check_and_update_ssid_bss(base, alerts, "FragileNet", "aa:bb:cc:dd:ee:03", None)

        self.assertEqual(alerts, [])
        self.assertEqual(
            base["ssid_bss"]["FragileNet"],
            {
                "aa:bb:cc:dd:ee:01": None,
                "aa:bb:cc:dd:ee:02": 2412,
                "aa:bb:cc:dd:ee:03": None,
            },
        )


class TestWatchdogStartupMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        rf_watchdog.ALERT_T.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_main_migrates_bloated_watchdog_json_on_startup(self):
        legacy_base = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "HomeWiFi", "first": 1000.0}},
            "ssid_bss": {
                "HomeWiFi": [
                    ["aa:bb:cc:dd:ee:01", 2412],
                    ["aa:bb:cc:dd:ee:01", 2412],
                    ["aa:bb:cc:dd:ee:01", 2437],
                    ["malformed"],
                ]
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(legacy_base, f)

        _init_rf_db(
            self.db_path,
            [
                ("aa:bb:cc:dd:ee:01", "HomeWiFi", 2437, -45, "WPA2", 1010.0),
                ("aa:bb:cc:dd:ee:02", "<hidden>", 2462, -60, "WPA2", 1010.0),
            ],
        )

        with (
            mock.patch.object(rf_watchdog, "DB", self.db_path),
            mock.patch.object(rf_watchdog, "STATE", self.state_path),
            mock.patch.object(rf_watchdog, "BASE", self.base_path),
            mock.patch.object(rf_watchdog, "OUT", self.out_path),
            mock.patch.object(rf_watchdog, "ha_push"),
            mock.patch.object(rf_watchdog.time, "sleep", side_effect=_StopWatchdogLoop),
        ):
            with self.assertRaises(_StopWatchdogLoop):
                rf_watchdog.main()

        with open(self.base_path, "r", encoding="utf-8") as f:
            migrated = json.load(f)

        self.assertEqual(migrated["ssid_bss"], {"HomeWiFi": {"aa:bb:cc:dd:ee:01": 2437}})
        self.assertIn("aa:bb:cc:dd:ee:01", migrated["bssids"])
        self.assertIn("aa:bb:cc:dd:ee:02", migrated["bssids"])


if __name__ == "__main__":
    unittest.main()
