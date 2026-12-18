#!/usr/bin/env python3
"""Offline unit tests for Wi-Fi telemetry parsers in deck_server.py and rf_collector.py."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server
import rf_collector


PROC_HEADER = (
    "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
    " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
)


class TestDeckServerWifiParser(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_parser_test_")

    def _write_proc(self, content):
        path = os.path.join(self.tmpdir, "wireless")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def test_space_padded_wlan0_maps_link_rssi_noise(self):
        proc = self._write_proc(
            PROC_HEADER
            + " wlan0: 0000   58.  -52.  -256        0      0      0      0      0        0\n"
        )
        res = deck_server.wifi(proc_path=proc)
        self.assertEqual(res, {"link": 58.0, "rssi": -52.0, "noise": -256.0})

    def test_unpadded_wlan0_maps_link_rssi_noise(self):
        proc = self._write_proc(
            PROC_HEADER
            + "wlan0: 0000 64. -48. -95. 0 0 0 0 0 0\n"
        )
        res = deck_server.wifi(proc_path=proc)
        self.assertEqual(res, {"link": 64.0, "rssi": -48.0, "noise": -95.0})

    def test_three_numeric_columns_omits_noise(self):
        proc = self._write_proc(PROC_HEADER + "  wlan0: 0000 42. -67.\n")
        res = deck_server.wifi(proc_path=proc)
        self.assertEqual(res, {"link": 42.0, "rssi": -67.0})

    def test_skips_non_wlan_and_malformed_lines(self):
        proc = self._write_proc(
            PROC_HEADER
            + "  eth0: 0000 99. -10. -90\n"
            + "  wlan0: 0000 50.\n"
            + "  wlan1: 0000 bad -55. -92\n"
            + "  wlan2: 0000 70. -45. -91 0 0 0 0 0 0\n"
        )
        res = deck_server.wifi(proc_path=proc)
        self.assertEqual(res, {"link": 70.0, "rssi": -45.0, "noise": -91.0})

    def test_dumpsys_fallback_when_proc_missing(self):
        missing = os.path.join(self.tmpdir, "does_not_exist")
        fake_proc = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "wifi"],
            returncode=0,
            stdout="mWifiInfo SSID: MyLabAP, BSSID: aa:bb:cc:dd:ee:ff, rssi[-61], linkSpeed: 72\n",
            stderr="",
        )
        with mock.patch.object(deck_server.subprocess, "run", return_value=fake_proc):
            res = deck_server.wifi(proc_path=missing)
        self.assertEqual(res, {"link": None, "rssi": -61})

    def test_returns_empty_dict_when_all_sources_unavailable(self):
        missing = os.path.join(self.tmpdir, "does_not_exist")
        with mock.patch.object(deck_server.subprocess, "run", side_effect=FileNotFoundError):
            res = deck_server.wifi(proc_path=missing)
        self.assertEqual(res, {})


class TestRfCollectorWifiPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        rf_collector.db_init()
        self.db = sqlite3.connect(self.db_path)
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db

    def test_standard_five_column_scan_results_row(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tMyLabAP\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out):
            rf_collector.wifi_poll(self.db, self.oui, st)

        row = self.db.execute(
            "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor FROM wifi WHERE bssid=?",
            ("aa:bb:cc:dd:ee:ff",),
        ).fetchone()
        self.assertEqual(
            row,
            ("aa:bb:cc:dd:ee:ff", "MyLabAP", 36, 5180, -54, "[WPA2-PSK-CCMP][ESS]", "LabVendor"),
        )
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertTrue(st["wifi_5ghz_seen"])

    def test_hidden_ssids_four_column_and_empty_fifth_column(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "11:22:33:44:55:66\t2437\t-67\t[WPA2-PSK-CCMP][ESS]\n"
            "22:33:44:55:66:77\t2484\t-72\t[ESS]\t\n"
            "33:44:55:66:77:88\t2412\t-61\t[WPA2-PSK-CCMP][ESS]\tMy Lab AP 2G\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out):
            rf_collector.wifi_poll(self.db, self.oui, st)

        rows = {
            r[0]: r[1:]
            for r in self.db.execute("SELECT bssid, ssid, chan, mhz, rssi, cipher FROM wifi").fetchall()
        }
        self.assertEqual(rows["11:22:33:44:55:66"], ("<hidden>", 6, 2437, -67, "[WPA2-PSK-CCMP][ESS]"))
        self.assertEqual(rows["22:33:44:55:66:77"], ("<hidden>", 14, 2484, -72, "[ESS]"))
        self.assertEqual(rows["33:44:55:66:77:88"], ("My Lab AP 2G", 1, 2412, -61, "[WPA2-PSK-CCMP][ESS]"))
        self.assertEqual(st["wifi_networks"], 3)
        self.assertFalse(st["wifi_5ghz_seen"])

    def test_malformed_lines_skipped_without_value_error(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "not_enough_cols\t5180\t-54\n"
            "aa:11:22:33:44:55\tnot_a_freq\t-54\t[ESS]\tBadFreq\n"
            "bb:11:22:33:44:55\t5180\t[WPA2-PSK-CCMP][ESS]\t[ESS]\tFlagsInRssi\n"
            "no_colon_bssid\t5180\t-54\t[ESS]\tBadBssid\n"
            "\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tMyLabAP\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        count = self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0]
        self.assertEqual(count, 1)

    def test_update_existing_bssid_records_rssi_hist(self):
        scan_1 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tMyLabAP\n"
        )
        scan_2 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-49\t[WPA2-PSK-CCMP][ESS]\tMyLabAP\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_1):
            rf_collector.wifi_poll(self.db, self.oui, st)
        with mock.patch.object(rf_collector, "wpa", return_value=scan_2):
            rf_collector.wifi_poll(self.db, self.oui, st)

        rssi = self.db.execute(
            "SELECT rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:ff",)
        ).fetchone()[0]
        self.assertEqual(rssi, -49)
        hist = self.db.execute(
            "SELECT v FROM rssi_hist WHERE key=?", ("w:aa:bb:cc:dd:ee:ff",)
        ).fetchone()
        self.assertIsNotNone(hist)
        self.assertEqual(hist[0], -49.0)

    def test_unreachable_socket_and_empty_dumpsys_sets_standby(self):
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)
        self.assertTrue(st["wifi"].startswith("STANDBY_CTRL_"))


if __name__ == "__main__":
    unittest.main()
