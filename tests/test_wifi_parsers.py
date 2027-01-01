#!/usr/bin/env python3
"""Offline unit tests for Wi-Fi telemetry parsers in deck_server.py and rf_collector.py."""

import json
import os
import shutil
import socket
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
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()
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
        t1 = 1_750_000_000.0
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value=scan_1),
            mock.patch.object(rf_collector.time, "time", return_value=t1),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)
        with (
            mock.patch.object(rf_collector, "wpa", return_value=scan_2),
            mock.patch.object(rf_collector.time, "time", return_value=t1 + 60.0),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        rssi = self.db.execute(
            "SELECT rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:ff",)
        ).fetchone()[0]
        self.assertEqual(rssi, -49)
        hists = [
            r[0]
            for r in self.db.execute(
                "SELECT v FROM rssi_hist WHERE key=? ORDER BY ts",
                ("w:aa:bb:cc:dd:ee:ff",),
            ).fetchall()
        ]
        self.assertEqual(hists, [-54.0, -49.0])

    def test_first_sighting_records_rssi_hist_wpa_ctrl_and_throttles_repeat(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-57\t[WPA2-PSK-CCMP][ESS]\tFirstSeenAP\n"
        )
        t1 = 1_750_000_000.0
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value=scan_out),
            mock.patch.object(rf_collector.time, "time", return_value=t1),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        rows = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:dd:ee:ff",),
        ).fetchall()
        self.assertEqual(rows, [("w:aa:bb:cc:dd:ee:ff", t1, -57.0)])

        # Immediate repeat within 60s stays throttled
        with (
            mock.patch.object(rf_collector, "wpa", return_value=scan_out.replace("-57", "-50")),
            mock.patch.object(rf_collector.time, "time", return_value=t1 + 15.0),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        rows_after = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:dd:ee:ff",),
        ).fetchall()
        self.assertEqual(rows_after, [("w:aa:bb:cc:dd:ee:ff", t1, -57.0)])

    def test_first_sighting_records_rssi_hist_dumpsys_fallback(self):
        t1 = 1_750_000_000.0
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("aa:bb:cc:11:22:33", 2437, -63, "FallbackAP")],
            ),
            mock.patch.object(rf_collector.time, "time", return_value=t1),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        rows = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:11:22:33",),
        ).fetchall()
        self.assertEqual(rows, [("w:aa:bb:cc:11:22:33", t1, -63.0)])

    def test_unreachable_socket_and_empty_dumpsys_sets_standby(self):
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)
        self.assertTrue(st["wifi"].startswith("STANDBY_CTRL_"))

    def test_disconnected_mwifiinfo_sentinels_write_zero_rows_and_set_standby_disconnected(self):
        disconnected_payloads = [
            (
                "mWifiInfo SSID: <unknown ssid>, BSSID: 00:00:00:00:00:00, "
                "MAC: 02:00:00:00:00:00, Supplicant state: DISCONNECTED, "
                "RSSI: -127, Link speed: -1Mbps, Frequency: -1MHz, Net ID: -1\n"
            ),
            (
                "mWifiInfo SSID: <unknown ssid>, BSSID: 00:00:00:00:00:00, "
                "MAC: 02:00:00:00:00:00, Supplicant state: DISCONNECTED, "
                "RSSI: -127, Link speed: -1Mbps, Frequency: 0MHz, Net ID: -1\n"
            ),
            (
                "mWifiInfo SSID: <unknown ssid>, BSSID: 00:00:00:00:00:00, "
                "MAC: 02:00:00:00:00:00, Supplicant state: DISCONNECTED, "
                "RSSI: -127, Link speed: -1Mbps, Frequency: 2437MHz, Net ID: -1\n"
            ),
            (
                "mWifiInfo SSID: StaleAP, BSSID: aa:bb:cc:dd:ee:ff, "
                "MAC: 02:00:00:00:00:00, Supplicant state: SCANNING, "
                "RSSI: -58, Link speed: 72Mbps, Frequency: 2437MHz, Net ID: 1\n"
            ),
        ]
        for payload in disconnected_payloads:
            fake_proc = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "wifi"],
                returncode=0,
                stdout=payload.encode("utf-8"),
                stderr=b"",
            )
            st = {}
            with (
                mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
                mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
            ):
                rf_collector.wifi_poll(self.db, self.oui, st)

            self.assertEqual(st["wifi"], "STANDBY_DISCONNECTED", msg=payload)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

    def test_connected_completed_mwifiinfo_records_live_rows(self):
        connected_payload = (
            "mWifiInfo SSID: FieldLab5G, BSSID: aa:bb:cc:11:22:33, "
            "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
            "RSSI: -58, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
        )
        fake_proc = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "wifi"],
            returncode=0,
            stdout=connected_payload.encode("utf-8"),
            stderr=b"",
        )
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertEqual(st["wifi_src"], "dumpsys")
        row = self.db.execute(
            "SELECT bssid, ssid, chan, mhz, rssi FROM wifi WHERE bssid=?",
            ("aa:bb:cc:11:22:33",),
        ).fetchone()
        self.assertEqual(row, ("aa:bb:cc:11:22:33", "FieldLab5G", 36, 5180, -58))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)

    def test_wpa_scan_results_rejects_sentinel_rows(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "00:00:00:00:00:00\t2437\t-55\t[ESS]\tZeroBssid\n"
            "aa:bb:cc:00:00:01\t0\t-55\t[ESS]\tZeroFreq\n"
            "aa:bb:cc:00:00:02\t2437\t-127\t[ESS]\tSentinelRssi\n"
            "aa:bb:cc:00:00:03\t2437\t-55\t[ESS]\t<unknown ssid>\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tValidWpaAP\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        rows = self.db.execute("SELECT bssid, ssid, mhz, rssi FROM wifi").fetchall()
        self.assertEqual(rows, [("aa:bb:cc:dd:ee:ff", "ValidWpaAP", 5180, -54)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)

    def test_mwifiinfo_parses_quoted_comma_internal_quotes_hidden_and_6ghz(self):
        cases = [
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:01, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -54, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n",
                "aa:bb:cc:11:22:01",
                ("MyLabAP", 36, 5180, -54, "LabVendor"),
            ),
            (
                'mWifiInfo SSID: "Lab, Floor 2", BSSID: aa:bb:cc:11:22:02, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -61, Link speed: 72Mbps, Frequency: 2437MHz, Net ID: 2\n",
                "aa:bb:cc:11:22:02",
                ("Lab, Floor 2", 6, 2437, -61, "LabVendor"),
            ),
            (
                'mWifiInfo SSID: ""Quoted"AP"", BSSID: aa:bb:cc:11:22:03, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -59, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 3\n",
                "aa:bb:cc:11:22:03",
                ('"Quoted"AP"', 36, 5180, -59, "LabVendor"),
            ),
            (
                'mWifiInfo SSID: "", BSSID: aa:bb:cc:11:22:04, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -65, Link speed: 72Mbps, Frequency: 2412MHz, Net ID: 4\n",
                "aa:bb:cc:11:22:04",
                ("<hidden>", 1, 2412, -65, "LabVendor"),
            ),
            (
                "mWifiInfo SSID: , BSSID: aa:bb:cc:11:22:05, "
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -66, Link speed: 72Mbps, Frequency: 2412MHz, Net ID: 5\n",
                "aa:bb:cc:11:22:05",
                ("<hidden>", 1, 2412, -66, "LabVendor"),
            ),
            (
                'mWifiInfo SSID: "Lab6E", BSSID: aa:bb:cc:11:22:06, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -52, Link speed: 1200Mbps, Frequency: 5955MHz, Net ID: 6\n",
                "aa:bb:cc:11:22:06",
                ("Lab6E", 1, 5955, -52, "LabVendor"),
            ),
        ]
        for payload, bssid, expected in cases:
            fake_proc = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "wifi"],
                returncode=0,
                stdout=payload.encode("utf-8"),
                stderr=b"",
            )
            st = {}
            with (
                mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
                mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
            ):
                rf_collector.wifi_poll(self.db, self.oui, st)

            self.assertEqual(st["wifi"], "LIVE", msg=payload)
            self.assertEqual(st["wifi_src"], "dumpsys", msg=payload)
            row = self.db.execute(
                "SELECT ssid, chan, mhz, rssi, vendor FROM wifi WHERE bssid=?",
                (bssid,),
            ).fetchone()
            self.assertEqual(row, expected, msg=payload)

    def test_dumpsys_update_persists_vendor_and_preserves_cipher(self):
        t0 = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:11:22:33", '"MyLabAP"', 36, 5180, -68, "[WPA2-PSK-CCMP][ESS]", "", t0, t0),
        )
        self.db.commit()

        connected_payload = (
            'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
            "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
            "RSSI: -51, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
        )
        fake_proc = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "wifi"],
            returncode=0,
            stdout=connected_payload.encode("utf-8"),
            stderr=b"",
        )
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
            mock.patch.object(rf_collector.time, "time", return_value=t0 + 65.0),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        row = self.db.execute(
            "SELECT ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi WHERE bssid=?",
            ("aa:bb:cc:11:22:33",),
        ).fetchone()
        self.assertEqual(
            row,
            ("MyLabAP", 36, 5180, -51, "[WPA2-PSK-CCMP][ESS]", "LabVendor", t0, t0 + 65.0),
        )

    def test_mwifiinfo_rejects_redacted_bssid_unknown_ssid_and_out_of_band_freq(self):
        rejected_payloads = [
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: 02:00:00:00:00:00, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: 00:00:00:00:00:00, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "<unknown ssid>", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
            ),
            (
                "mWifiInfo SSID: <UNKNOWN SSID>, BSSID: aa:bb:cc:11:22:33, "
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -127, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 2399MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 2501MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 4899MHz, Net ID: 1\n"
            ),
            (
                'mWifiInfo SSID: "MyLabAP", BSSID: aa:bb:cc:11:22:33, '
                "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
                "RSSI: -55, Link speed: 433Mbps, Frequency: 7126MHz, Net ID: 1\n"
            ),
        ]
        for payload in rejected_payloads:
            fake_proc = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "wifi"],
                returncode=0,
                stdout=payload.encode("utf-8"),
                stderr=b"",
            )
            st = {}
            with (
                mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
                mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
            ):
                rf_collector.wifi_poll(self.db, self.oui, st)

            self.assertEqual(st["wifi"], "STANDBY_DISCONNECTED", msg=payload)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0, msg=payload)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0, msg=payload)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0, msg=payload)

    def test_android_cmd_env_prepends_system_bin_when_missing(self):
        chroot_env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/root"}
        env = rf_collector._android_cmd_env(chroot_env)
        self.assertEqual(
            env["PATH"],
            "/system/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        )
        self.assertEqual(env["HOME"], "/root")
        self.assertEqual(chroot_env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

        already_set = {"PATH": "/usr/bin:/system/bin:/bin"}
        self.assertEqual(
            rf_collector._android_cmd_env(already_set)["PATH"],
            "/usr/bin:/system/bin:/bin",
        )

        self.assertEqual(rf_collector._android_cmd_env({})["PATH"], "/system/bin")
        self.assertEqual(rf_collector._android_cmd_env({"PATH": ""})["PATH"], "/system/bin")

    def test_dumpsys_bss_invokes_direct_binary_with_android_path_and_parses_bytes(self):
        payload = (
            "mWifiInfo SSID: FieldLab5G, BSSID: aa:bb:cc:11:22:33, "
            "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
            "RSSI: -58, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
        )
        fake_proc = subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "wifi"],
            returncode=0,
            stdout=payload.encode("utf-8"),
            stderr=b"",
        )
        chroot_env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        with (
            mock.patch.dict(rf_collector.os.environ, chroot_env, clear=True),
            mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc) as run_mock,
        ):
            rows = rf_collector.dumpsys_bss()

        self.assertEqual(rows, [("aa:bb:cc:11:22:33", 5180, -58, "FieldLab5G")])
        self.assertFalse(rf_collector._LAST_DUMPSYS_DISCONNECTED)
        run_mock.assert_called_once()
        args, kwargs = run_mock.call_args
        self.assertEqual(args, (["/system/bin/dumpsys", "wifi"],))
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(
            kwargs["env"]["PATH"],
            "/system/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        )

    def test_dumpsys_bss_nonzero_exit_returns_empty_and_clears_disconnected_flag(self):
        partial_payload = (
            "mWifiInfo SSID: FieldLab5G, BSSID: aa:bb:cc:11:22:33, "
            "MAC: 02:00:00:00:00:00, Supplicant state: COMPLETED, "
            "RSSI: -58, Link speed: 433Mbps, Frequency: 5180MHz, Net ID: 1\n"
        )
        disconnected_payload = (
            "mWifiInfo SSID: <unknown ssid>, BSSID: 00:00:00:00:00:00, "
            "MAC: 02:00:00:00:00:00, Supplicant state: DISCONNECTED, "
            "RSSI: -127, Link speed: -1Mbps, Frequency: -1MHz, Net ID: -1\n"
        )
        for payload in (partial_payload, disconnected_payload, ""):
            rf_collector._LAST_DUMPSYS_DISCONNECTED = True
            fake_proc = subprocess.CompletedProcess(
                args=["/system/bin/dumpsys", "wifi"],
                returncode=1,
                stdout=payload.encode("utf-8"),
                stderr=b"Can't find service: wifi\n",
            )
            st = {}
            with (
                mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
                mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc),
            ):
                rows = rf_collector.dumpsys_bss()
                self.assertEqual(rows, [], msg=payload)
                self.assertFalse(rf_collector._LAST_DUMPSYS_DISCONNECTED, msg=payload)
                rf_collector.wifi_poll(self.db, self.oui, st)
            self.assertTrue(st["wifi"].startswith("STANDBY_CTRL_"), msg=payload)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_dumpsys_bss_handles_missing_binary_timeout_and_os_error(self):
        exceptions = (
            FileNotFoundError("/system/bin/dumpsys"),
            subprocess.TimeoutExpired(cmd=["/system/bin/dumpsys", "wifi"], timeout=15),
            OSError("exec format error"),
        )
        for exc in exceptions:
            rf_collector._LAST_DUMPSYS_DISCONNECTED = True
            st = {}
            with (
                mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
                mock.patch.object(rf_collector.subprocess, "run", side_effect=exc),
            ):
                rows = rf_collector.dumpsys_bss()
                self.assertEqual(rows, [], msg=repr(exc))
                self.assertFalse(rf_collector._LAST_DUMPSYS_DISCONNECTED, msg=repr(exc))
                rf_collector.wifi_poll(self.db, self.oui, st)
            self.assertTrue(st["wifi"].startswith("STANDBY_CTRL_"), msg=repr(exc))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)


class TestRfCollectorWifiscanPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wifiscan_test_")
        os.chmod(self.tmpdir, 0o700)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.scan_path = os.path.join(self.tmpdir, "wifi_scan.json")
        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        rf_collector.DB = self.db_path
        rf_collector.WIFISCAN_PATHS = (self.scan_path,)
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_scan(self, payload, path=None, mode=0o600):
        target = self.scan_path if path is None else path
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.chmod(target, mode)

    def test_first_sighting_records_rssi_hist_and_uses_sample_ts(self):
        scan_ts = 1_750_000_000.0
        now = scan_ts + 5.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [
                    ["LabAP", "aa:bb:cc:dd:ee:ff", -56, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            }
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=now):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertEqual(st["wifi_src"], "wifiscan")

        wifi_row = self.db.execute(
            "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi WHERE bssid=?",
            ("aa:bb:cc:dd:ee:ff",),
        ).fetchone()
        self.assertEqual(
            wifi_row,
            ("aa:bb:cc:dd:ee:ff", "LabAP", 36, 5180, -56, "[WPA2-PSK-CCMP][ESS]", "LabVendor", scan_ts, scan_ts),
        )
        event_rows = self.db.execute("SELECT ts, src, kind, data FROM events").fetchall()
        self.assertEqual(event_rows, [(scan_ts, "wifi", "new_bss", "aa:bb:cc:dd:ee:ff LabAP")])
        hist_rows = self.db.execute("SELECT key, ts, v FROM rssi_hist").fetchall()
        self.assertEqual(hist_rows, [("w:aa:bb:cc:dd:ee:ff", scan_ts, -56.0)])

    def test_clock_skew_clamps_sample_ts_to_now(self):
        now = 1_750_000_000.0
        future_ts = now + 45.0
        self._write_scan(
            {
                "ts": future_ts,
                "rows": [
                    ["SkewAP", "aa:bb:cc:11:22:33", -60, 6, 2437, "[ESS]"],
                ],
            }
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=now):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        first_ts, last_ts = self.db.execute(
            "SELECT first, last FROM wifi WHERE bssid=?", ("aa:bb:cc:11:22:33",)
        ).fetchone()
        self.assertEqual((first_ts, last_ts), (now, now))
        hist_rows = self.db.execute("SELECT key, ts, v FROM rssi_hist").fetchall()
        self.assertEqual(hist_rows, [("w:aa:bb:cc:11:22:33", now, -60.0)])

    def test_unchanged_snapshot_deduplicated_over_120s_window(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [
                    ["StableAP", "aa:bb:cc:dd:ee:01", -52, 1, 2412, "[WPA2-PSK-CCMP][ESS]"],
                    ["StableAP2", "aa:bb:cc:dd:ee:02", -64, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            }
        )
        for offset in range(0, 121, 15):
            st = {}
            with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + offset):
                ok = rf_collector.wifiscan_poll(self.db, self.oui, st)
            self.assertTrue(ok)
            self.assertEqual(st["wifi"], "LIVE")
            self.assertEqual(st["wifi_networks"], 2)
            self.assertEqual(st["wifi_src"], "wifiscan")

        wifi_rows = self.db.execute(
            "SELECT bssid, first, last FROM wifi ORDER BY bssid"
        ).fetchall()
        self.assertEqual(
            wifi_rows,
            [
                ("aa:bb:cc:dd:ee:01", scan_ts, scan_ts),
                ("aa:bb:cc:dd:ee:02", scan_ts, scan_ts),
            ],
        )
        hist_rows = self.db.execute("SELECT key, ts, v FROM rssi_hist ORDER BY key, ts").fetchall()
        self.assertEqual(
            hist_rows,
            [
                ("w:aa:bb:cc:dd:ee:01", scan_ts, -52.0),
                ("w:aa:bb:cc:dd:ee:02", scan_ts, -64.0),
            ],
        )

    def test_older_snapshot_skipped_and_newer_snapshot_ingested(self):
        t0 = 1_750_000_000.0
        self._write_scan(
            {
                "ts": t0,
                "rows": [["NewAP", "aa:bb:cc:dd:ee:10", -55, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Older timestamp within 120s should not overwrite DB
        self._write_scan(
            {
                "ts": t0 - 10.0,
                "rows": [["OldAP", "aa:bb:cc:dd:ee:10", -90, 6, 2437, "[ESS]"]],
            }
        )
        st_old = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 15.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st_old))
        self.assertEqual(st_old["wifi_networks"], 1)
        row = self.db.execute("SELECT ssid, rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:10",)).fetchone()
        self.assertEqual(row, ("NewAP", -55, t0))

        # Newer timestamp >= 60s later updates wifi and appends rssi_hist
        t1 = t0 + 65.0
        self._write_scan(
            {
                "ts": t1,
                "rows": [["NewAP", "aa:bb:cc:dd:ee:10", -48, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t1 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))
        row = self.db.execute("SELECT ssid, rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:10",)).fetchone()
        self.assertEqual(row, ("NewAP", -48, t1))
        hist_rows = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY ts", ("w:aa:bb:cc:dd:ee:10",)
        ).fetchall()
        self.assertEqual(hist_rows, [(t0, -55.0), (t1, -48.0)])

    def test_stale_snapshot_after_120s_falls_back_in_wifi_poll(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [["FreshAP", "aa:bb:cc:dd:ee:20", -58, 1, 2412, "[ESS]"]],
            }
        )
        st1 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 10.0):
            rf_collector.wifi_poll(self.db, self.oui, st1)
        self.assertEqual(st1["wifi_src"], "wifiscan")

        # After 120s, wifiscan_poll returns False and wifi_poll falls back to dumpsys/wpa
        st2 = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 121.0),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("11:22:33:44:55:66", 2437, -65, "FallbackAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st2)
        self.assertEqual(st2["wifi"], "LIVE")
        self.assertEqual(st2["wifi_src"], "dumpsys")
        self.assertEqual(st2["wifi_networks"], 1)

    def test_null_empty_whitespace_ssids_and_malformed_rows(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [
                    [None, "aa:bb:cc:00:00:01", -61, 1, 2412, None],
                    ["", "aa:bb:cc:00:00:02", -62, 6, 2437, ""],
                    ["   \t ", "aa:bb:cc:00:00:03", -63, 11, 2462, "[ESS]"],
                    ["ValidAP", "aa:bb:cc:00:00:04", -50, 36, 5180],
                    # Malformed rows that must be skipped without aborting the batch
                    ["BadBssidInt", 12345, -55, 1, 2412, "[ESS]"],
                    ["BadBssidNone", None, -55, 1, 2412, "[ESS]"],
                    ["BadCapsList", "aa:bb:cc:00:00:05", -55, 1, 2412, ["WPA2"]],
                    ["BadLvl", "aa:bb:cc:00:00:06", "not_int", 1, 2412, "[ESS]"],
                    ["BadBool", "aa:bb:cc:00:00:07", True, 1, 2412, "[ESS]"],
                    ["ShortRow", "aa:bb:cc:00:00:08", -55, 1],
                    "not_a_list",
                ],
            }
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi_networks"], 4)
        rows = {
            r[0]: r[1:]
            for r in self.db.execute("SELECT bssid, ssid, cipher, rssi FROM wifi").fetchall()
        }
        self.assertEqual(
            rows,
            {
                "aa:bb:cc:00:00:01": ("<hidden>", "?", -61),
                "aa:bb:cc:00:00:02": ("<hidden>", "?", -62),
                "aa:bb:cc:00:00:03": ("<hidden>", "[ESS]", -63),
                "aa:bb:cc:00:00:04": ("ValidAP", "?", -50),
            },
        )
        events = sorted(
            r[0] for r in self.db.execute("SELECT data FROM events").fetchall()
        )
        self.assertEqual(
            events,
            [
                "aa:bb:cc:00:00:01 <hidden>",
                "aa:bb:cc:00:00:02 <hidden>",
                "aa:bb:cc:00:00:03 <hidden>",
                "aa:bb:cc:00:00:04 ValidAP",
            ],
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 4)

    def test_invalid_doc_and_ts_return_false_without_raising(self):
        for payload in (
            ["not", "a", "dict"],
            {"rows": [["AP", "aa:bb:cc:00:00:01", -50, 1, 2412, "[ESS]"]]},
            {"ts": "not-a-number", "rows": [["AP", "aa:bb:cc:00:00:01", -50, 1, 2412, "[ESS]"]]},
            {"ts": True, "rows": [["AP", "aa:bb:cc:00:00:01", -50, 1, 2412, "[ESS]"]]},
            {"ts": 1_750_000_000.0, "rows": "not-a-list"},
        ):
            self._write_scan(payload)
            with mock.patch.object(rf_collector.time, "time", return_value=1_750_000_000.0):
                self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_future_snapshot_beyond_skew_limit_ignored_and_allows_fallback(self):
        now = 1_750_000_000.0
        self._write_scan(
            {
                "ts": now + 3600.0,
                "rows": [["FutureAP", "aa:bb:cc:dd:ee:30", -55, 6, 2437, "[ESS]"]],
            }
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=now):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)
        self.assertFalse(ok)
        self.assertEqual(st, {})
        self.assertEqual(rf_collector.WIFISCAN_LAST, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

        # wifi_poll falls back instead of reporting stale LIVE
        st_fb = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=now),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("11:22:33:44:55:66", 2437, -62, "FallbackAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_fb)
        self.assertEqual(st_fb["wifi"], "LIVE")
        self.assertEqual(st_fb["wifi_src"], "dumpsys")

        # Subsequent valid wifiscan snapshot is ingested normally
        self._write_scan(
            {
                "ts": now + 5.0,
                "rows": [["RecoveredAP", "aa:bb:cc:dd:ee:31", -51, 36, 5180, "[ESS]"]],
            }
        )
        st_rec = {}
        with mock.patch.object(rf_collector.time, "time", return_value=now + 6.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st_rec))
        self.assertEqual(st_rec["wifi_src"], "wifiscan")
        row = self.db.execute(
            "SELECT ssid, rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:31",)
        ).fetchone()
        self.assertEqual(row, ("RecoveredAP", -51, now + 5.0))

    def test_recovery_after_clamped_forward_skew(self):
        t0 = 1_750_000_000.0
        self._write_scan(
            {
                "ts": t0 + 45.0,
                "rows": [["SkewAP", "aa:bb:cc:dd:ee:40", -60, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        row = self.db.execute(
            "SELECT rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:40",)
        ).fetchone()
        self.assertEqual(row, (-60, t0))

        # Unchanged snapshot polled 10s later remains deduplicated
        st_dup = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 10.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st_dup))
        self.assertEqual(st_dup["wifi_networks"], 1)
        row = self.db.execute(
            "SELECT rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:40",)
        ).fetchone()
        self.assertEqual(row, (-60, t0))

        # New snapshot at t0 + 20s has raw ts < t0 + 45s but sample_ts > cached sample_ts (t0)
        self._write_scan(
            {
                "ts": t0 + 20.0,
                "rows": [["SkewAP", "aa:bb:cc:dd:ee:40", -52, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 20.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))
        row = self.db.execute(
            "SELECT rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:40",)
        ).fetchone()
        self.assertEqual(row, (-52, t0 + 20.0))

    def test_recovery_after_backward_clock_step_and_rssi_hist_updates(self):
        t0 = 1_750_000_000.0
        self._write_scan(
            {
                "ts": t0,
                "rows": [["StepAP", "aa:bb:cc:dd:ee:50", -55, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Backward SNTP clock step of -3600s
        t1 = t0 - 3600.0
        self._write_scan(
            {
                "ts": t1,
                "rows": [["StepAP", "aa:bb:cc:dd:ee:50", -49, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t1):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        row = self.db.execute(
            "SELECT rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:50",)
        ).fetchone()
        self.assertEqual(row, (-49, t1))
        hist_rows = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY rowid",
            ("w:aa:bb:cc:dd:ee:50",),
        ).fetchall()
        self.assertEqual(hist_rows, [(t0, -55.0), (t1, -49.0)])

        # Unchanged snapshot after backward step stays deduplicated
        with mock.patch.object(rf_collector.time, "time", return_value=t1 + 10.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))
        hist_rows_dup = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY rowid",
            ("w:aa:bb:cc:dd:ee:50",),
        ).fetchall()
        self.assertEqual(hist_rows_dup, [(t0, -55.0), (t1, -49.0)])

        # Subsequent snapshot >= 60s after stepped time appends rssi_hist
        t2 = t1 + 65.0
        self._write_scan(
            {
                "ts": t2,
                "rows": [["StepAP", "aa:bb:cc:dd:ee:50", -46, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t2):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))
        hist_rows_after = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY rowid",
            ("w:aa:bb:cc:dd:ee:50",),
        ).fetchall()
        self.assertEqual(hist_rows_after, [(t0, -55.0), (t1, -49.0), (t2, -46.0)])

    def test_wifiscan_rejects_sentinel_rows_and_falls_back_when_all_invalid(self):
        t0 = 1_750_000_000.0
        sentinel_rows = [
            ["ZeroBssid", "00:00:00:00:00:00", -55, 6, 2437, "[ESS]"],
            ["ZeroFreq", "aa:bb:cc:00:00:11", -55, 0, 0, "[ESS]"],
            ["SentinelRssi", "aa:bb:cc:00:00:12", -127, 6, 2437, "[ESS]"],
            ["<unknown ssid>", "aa:bb:cc:00:00:13", -55, 6, 2437, "[ESS]"],
        ]
        self._write_scan({"ts": t0, "rows": sentinel_rows})

        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 1.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

        # wifi_poll falls back when all rows in wifi_scan.json are invalid
        st_fb = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=t0 + 2.0),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("11:22:33:44:55:66", 2437, -64, "FallbackAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_fb)
        self.assertEqual(st_fb["wifi"], "LIVE")
        self.assertEqual(st_fb["wifi_src"], "dumpsys")

        # Mixed snapshot ingests only the valid row
        self._write_scan(
            {
                "ts": t0 + 10.0,
                "rows": sentinel_rows
                + [["ValidScanAP", "aa:bb:cc:dd:ee:60", -53, 36, 5180, "[WPA2-PSK-CCMP][ESS]"]],
            }
        )
        st_mixed = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 11.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st_mixed))
        self.assertEqual(st_mixed["wifi"], "LIVE")
        self.assertEqual(st_mixed["wifi_networks"], 1)
        self.assertEqual(st_mixed["wifi_src"], "wifiscan")
        wifi_bssids = {r[0] for r in self.db.execute("SELECT bssid FROM wifi").fetchall()}
        self.assertEqual(wifi_bssids, {"11:22:33:44:55:66", "aa:bb:cc:dd:ee:60"})

    def test_newer_snapshot_within_60s_updates_wifi_but_throttles_rssi_hist(self):
        t0 = 1_750_000_000.0
        self._write_scan(
            {
                "ts": t0,
                "rows": [["ThrottleAP", "aa:bb:cc:dd:ee:30", -62, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Newer snapshot 15s later updates wifi.rssi/last, but rssi_hist stays throttled
        t1 = t0 + 15.0
        self._write_scan(
            {
                "ts": t1,
                "rows": [["ThrottleAP", "aa:bb:cc:dd:ee:30", -54, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t1 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        row = self.db.execute(
            "SELECT rssi, last FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:30",)
        ).fetchone()
        self.assertEqual(row, (-54, t1))
        hist_rows = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY ts", ("w:aa:bb:cc:dd:ee:30",)
        ).fetchall()
        self.assertEqual(hist_rows, [(t0, -62.0)])

        # Snapshot at +60s appends a second rssi_hist sample
        t2 = t0 + 60.0
        self._write_scan(
            {
                "ts": t2,
                "rows": [["ThrottleAP", "aa:bb:cc:dd:ee:30", -49, 6, 2437, "[ESS]"]],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t2 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        hist_rows = self.db.execute(
            "SELECT ts, v FROM rssi_hist WHERE key=? ORDER BY ts", ("w:aa:bb:cc:dd:ee:30",)
        ).fetchall()
        self.assertEqual(hist_rows, [(t0, -62.0), (t2, -49.0)])

    def test_mixed_case_bssid_deduplication_across_writers_and_oui_lookup(self):
        t0 = 1_750_000_000.0
        # 1. First sighting via wifiscan_poll with uppercase BSSID (and duplicate mixed-case row)
        self._write_scan(
            {
                "ts": t0,
                "rows": [
                    ["CaseAP", "AA:BB:CC:DD:EE:FF", -60, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                    ["CaseAP", "Aa:Bb:Cc:Dd:Ee:Ff", -58, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # 2. Update via dumpsys_bss fallback after 60s with mixed-case BSSID
        t1 = t0 + 65.0
        st_dumpsys = {}
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("AA:bb:CC:dd:EE:ff", 5180, -52, "CaseAP")],
            ),
            mock.patch.object(rf_collector.time, "time", return_value=t1),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_dumpsys)
        self.assertEqual(st_dumpsys["wifi_src"], "dumpsys")

        # 3. Update via wpa SCAN_RESULTS after another 60s with uppercase BSSID
        t2 = t1 + 65.0
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "AA:BB:CC:DD:EE:FF\t5180\t-47\t[WPA2-PSK-CCMP][ESS]\tCaseAP\n"
        )
        st_wpa = {}
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value=scan_out),
            mock.patch.object(rf_collector.time, "time", return_value=t2),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_wpa)
        self.assertEqual(st_wpa["wifi"], "LIVE")

        wifi_rows = self.db.execute(
            "SELECT bssid, ssid, rssi, vendor, first, last FROM wifi"
        ).fetchall()
        self.assertEqual(
            wifi_rows,
            [("aa:bb:cc:dd:ee:ff", "CaseAP", -47, "LabVendor", t0, t2)],
        )
        event_rows = self.db.execute("SELECT kind, data FROM events").fetchall()
        self.assertEqual(event_rows, [("new_bss", "aa:bb:cc:dd:ee:ff CaseAP")])
        hist_rows = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist ORDER BY ts"
        ).fetchall()
        self.assertEqual(
            hist_rows,
            [
                ("w:aa:bb:cc:dd:ee:ff", t0, -60.0),
                ("w:aa:bb:cc:dd:ee:ff", t1, -52.0),
                ("w:aa:bb:cc:dd:ee:ff", t2, -47.0),
            ],
        )

    def test_field_bundle_normalizes_legacy_uppercase_wifi_and_rssi_hist(self):
        now = 1_750_000_000.0
        # Simulate a legacy rf.db containing uppercase BSSID in wifi and mixed-case rssi_hist keys
        self.db.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?,?,?,?,?,?,?,?,?)",
            ("AA:BB:CC:DD:EE:FF", "LegacyUpperAP", 36, 5180, -55, "[ESS]", "LabVendor", now - 600, now),
        )
        self.db.execute(
            "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
            ("w:AA:BB:CC:DD:EE:FF", now - 300, -62.0),
        )
        self.db.execute(
            "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
            ("w:Aa:Bb:Cc:Dd:Ee:Ff", now - 240, -58.0),
        )
        self.db.execute(
            "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
            ("w:aa:bb:cc:dd:ee:ff", now - 180, -54.0),
        )
        self.db.execute(
            "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
            (now - 200, "watchdog", "NEW_BSSID", "AA:BB:CC:DD:EE:FF LegacyUpperAP"),
        )
        self.db.commit()

        orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path
        try:
            with mock.patch("time.time", return_value=now):
                bundle = deck_server.field_bundle()
        finally:
            deck_server.RFDB = orig_rfdb

        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("w:aa:bb:cc:dd:ee:ff", by_key)
        self.assertEqual(len(by_key), 1)
        entry = by_key["w:aa:bb:cc:dd:ee:ff"]
        self.assertEqual(entry["mhz"], 5180.0)
        self.assertEqual(entry["label"], "LegacyUpperAP")
        samples = [ord(ch) - 143 for ch in entry["row"] if ch != " "]
        self.assertEqual(sorted(samples), [-62, -58, -54])
        self.assertEqual(
            bundle["evts"],
            [
                {
                    "t": now - 200,
                    "mhz": 5180.0,
                    "rule": "NEW_BSSID",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:ff",
                    "detail": "AA:BB:CC:DD:EE:FF LegacyUpperAP",
                }
            ],
        )

    def test_read_trusted_json_with_stat_returns_payload_and_file_sig(self):
        payload = {
            "ts": 1_750_000_000.0,
            "rows": [["StatAP", "aa:bb:cc:dd:ee:70", -55, 6, 2437, "[ESS]"]],
        }
        self._write_scan(payload, mode=0o600)
        expected_st = os.stat(self.scan_path)

        data, file_sig = rf_collector.trusted_io.read_trusted_json_with_stat(
            self.scan_path,
            max_bytes=rf_collector.WIFISCAN_MAX_BYTES,
            require_root_owner=False,
        )
        self.assertEqual(data, payload)
        self.assertEqual(file_sig, (expected_st.st_mtime_ns, expected_st.st_size))

    def test_wifiscan_rejects_symlink_and_falls_back(self):
        scan_ts = 1_750_000_000.0
        target = os.path.join(self.tmpdir, "real_scan.json")
        symlink = os.path.join(self.tmpdir, "wifi_scan_link.json")
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [["SymlinkAP", "aa:bb:cc:dd:ee:71", -52, 1, 2412, "[ESS]"]],
            },
            path=target,
            mode=0o600,
        )
        os.symlink(target, symlink)

        # Single symlink path is rejected and wifi_poll falls back to dumpsys
        rf_collector.WIFISCAN_PATHS = (symlink,)
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

        st_fb = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("11:22:33:44:55:66", 2437, -64, "FallbackAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_fb)
        self.assertEqual(st_fb["wifi"], "LIVE")
        self.assertEqual(st_fb["wifi_src"], "dumpsys")

        # When a second trusted path follows the symlink, wifiscan_poll skips to it
        second_path = os.path.join(self.tmpdir, "fallback_wifi_scan.json")
        self._write_scan(
            {
                "ts": scan_ts + 5.0,
                "rows": [["SecondPathAP", "aa:bb:cc:dd:ee:72", -48, 36, 5180, "[ESS]"]],
            },
            path=second_path,
            mode=0o600,
        )
        rf_collector.WIFISCAN_PATHS = (symlink, second_path)
        st_second = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 6.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st_second))
        self.assertEqual(st_second["wifi"], "LIVE")
        self.assertEqual(st_second["wifi_src"], "wifiscan")
        self.assertEqual(st_second["wifi_networks"], 1)
        row = self.db.execute(
            "SELECT ssid, rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:72",)
        ).fetchone()
        self.assertEqual(row, ("SecondPathAP", -48))

    def test_wifiscan_rejects_fifo_without_blocking(self):
        fifo_path = os.path.join(self.tmpdir, "wifi_scan.fifo")
        os.mkfifo(fifo_path, 0o600)
        rf_collector.WIFISCAN_PATHS = (fifo_path,)

        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=1_750_000_000.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_wifiscan_rejects_oversized_file(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [["HugeAP", "aa:bb:cc:dd:ee:73", -55, 6, 2437, "[ESS]"]],
                "pad": "A" * (rf_collector.WIFISCAN_MAX_BYTES + 1024),
            },
            mode=0o600,
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_wifiscan_rejects_group_and_world_writable_file(self):
        scan_ts = 1_750_000_000.0
        for mode in (0o666, 0o664, 0o620, 0o602):
            path = os.path.join(self.tmpdir, "wifi_scan_%o.json" % mode)
            self._write_scan(
                {
                    "ts": scan_ts,
                    "rows": [["WritableAP", "aa:bb:cc:dd:ee:74", -55, 6, 2437, "[ESS]"]],
                },
                path=path,
                mode=mode,
            )
            rf_collector.WIFISCAN_PATHS = (path,)
            st = {}
            with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
                self.assertFalse(
                    rf_collector.wifiscan_poll(self.db, self.oui, st),
                    msg="Expected rejection for mode %04o" % mode,
                )
            self.assertEqual(st, {}, msg="Expected empty status for mode %04o" % mode)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_wifiscan_rejects_symlink_or_writable_parent_directory(self):
        scan_ts = 1_750_000_000.0
        real_dir = os.path.join(self.tmpdir, "real_scan_dir")
        os.mkdir(real_dir, 0o700)
        file_in_real = os.path.join(real_dir, "wifi_scan.json")
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [["DirAP", "aa:bb:cc:dd:ee:75", -55, 6, 2437, "[ESS]"]],
            },
            path=file_in_real,
            mode=0o600,
        )

        # Symlinked parent directory
        link_dir = os.path.join(self.tmpdir, "link_scan_dir")
        os.symlink(real_dir, link_dir)
        rf_collector.WIFISCAN_PATHS = (os.path.join(link_dir, "wifi_scan.json"),)
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Group-writable and world-writable parent directories
        rf_collector.WIFISCAN_PATHS = (file_in_real,)
        for dmode in (0o770, 0o775, 0o777):
            os.chmod(real_dir, dmode)
            with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0):
                self.assertFalse(
                    rf_collector.wifiscan_poll(self.db, self.oui, {}),
                    msg="Expected rejection for parent dir mode %04o" % dmode,
                )
        os.chmod(real_dir, 0o700)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_wifiscan_accepts_non_root_owned_file_under_root_euid(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [["AppOwnedAP", "aa:bb:cc:dd:ee:76", -51, 36, 5180, "[WPA2-PSK-CCMP][ESS]"]],
            },
            mode=0o600,
        )

        real_lstat = os.lstat
        real_fstat = os.fstat

        def _app_stat_result(st_res):
            return os.stat_result(
                (
                    st_res.st_mode,
                    st_res.st_ino,
                    st_res.st_dev,
                    st_res.st_nlink,
                    10154,  # non-root Android app UID
                    10154,  # non-root Android app GID
                    st_res.st_size,
                    st_res.st_atime,
                    st_res.st_mtime,
                    st_res.st_ctime,
                )
            )

        st = {}
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("os.lstat", side_effect=lambda p: _app_stat_result(real_lstat(p))),
            mock.patch("os.fstat", side_effect=lambda fd: _app_stat_result(real_fstat(fd))),
            mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 2.0),
        ):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertEqual(st["wifi_src"], "wifiscan")
        row = self.db.execute(
            "SELECT ssid, rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:76",)
        ).fetchone()
        self.assertEqual(row, ("AppOwnedAP", -51))


class TestRfCollectorWpaChunking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wpa_chunk_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_wpa_with_chunks(self, recv_side_effect):
        fake_sock = mock.MagicMock()
        fake_sock.recv.side_effect = recv_side_effect
        with (
            mock.patch.object(
                rf_collector,
                "resolve_wpa_socket",
                return_value="/data/vendor/wifi/wpa/sockets/wlan0",
            ),
            mock.patch.object(rf_collector.socket, "socket", return_value=fake_sock),
            mock.patch.object(rf_collector.os, "chmod"),
            mock.patch.object(rf_collector.os, "unlink"),
        ):
            result = rf_collector.wpa("SCAN_RESULTS")
        return result, fake_sock

    def test_wpa_reads_large_80_ap_scan_in_single_65536_recv(self):
        lines = ["bssid / frequency / signal level / flags / ssid"]
        for i in range(80):
            lines.append(
                f"aa:bb:cc:00:{i // 256:02x}:{i % 256:02x}\t5180\t{-40 - (i % 40)}\t[WPA2-PSK-CCMP][ESS]\tLabAP_{i:02d}"
            )
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        self.assertGreater(len(payload), 4096)

        result, fake_sock = self._run_wpa_with_chunks([payload])
        fake_sock.recv.assert_called_once_with(65536)
        self.assertEqual(result, payload.decode("utf-8"))

        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=result):
            rf_collector.wifi_poll(self.db, {}, st)
        self.assertEqual(st["wifi_networks"], 80)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 80)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 80)

    def test_wpa_joins_multi_chunk_reply_without_splitting_mid_line(self):
        lines = ["bssid / frequency / signal level / flags / ssid"]
        i = 0
        while len("\n".join(lines).encode("utf-8")) < 66000:
            lines.append(
                f"de:ad:be:ef:{i // 256:02x}:{i % 256:02x}\t5180\t{-45 - (i % 30)}\t[WPA2-PSK-CCMP][ESS]\tChunkAP_{i:04d}"
            )
            i += 1
        full_payload = ("\n".join(lines) + "\n").encode("utf-8")
        chunk1 = full_payload[:65536]
        chunk2 = full_payload[65536:]
        # Confirm boundary falls mid-line (not on a newline)
        self.assertNotEqual(chunk1[-1:], b"\n")
        self.assertNotEqual(chunk2[:1], b"\n")

        result, fake_sock = self._run_wpa_with_chunks([chunk1, chunk2])
        self.assertEqual(fake_sock.recv.call_args_list, [mock.call(65536), mock.call(65536)])
        self.assertEqual(result, full_payload.decode("utf-8"))

        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=result):
            rf_collector.wifi_poll(self.db, {}, st)
        self.assertEqual(st["wifi_networks"], i)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], i)

    def test_wpa_breaks_cleanly_on_timeout_after_full_chunk(self):
        chunk1 = b"a" * 65536
        result, fake_sock = self._run_wpa_with_chunks([chunk1, socket.timeout("timed out")])
        self.assertEqual(result, "a" * 65536)
        self.assertEqual(fake_sock.recv.call_count, 2)


class _StopMainLoop(Exception):
    pass


class TestRfCollectorMainLoopGuard(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_main_guard_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_main_survives_transient_sqlite_error_rolls_back_and_sleeps(self):
        class _SpyDB:
            def __init__(self, inner):
                self._inner = inner
                self.rollbacks = 0

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                self.rollbacks += 1
                return self._inner.rollback()

        spy_db = _SpyDB(self.db)
        poll_calls = 0
        sleep_calls = []

        def _flaky_wifi_poll(db, oui, st):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                raise sqlite3.OperationalError("database is locked")
            st["wifi"] = "LIVE"
            st["wifi_networks"] = 1

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            if len(sleep_calls) >= 2:
                raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=spy_db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=_flaky_wifi_poll),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector, "log") as mock_log,
            mock.patch.object(rf_collector.os.path, "exists", return_value=True),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(poll_calls, 2)
        self.assertEqual(spy_db.rollbacks, 1)
        self.assertEqual(len(sleep_calls), 2)
        mock_log.assert_called_once()
        self.assertIn("database is locked", str(mock_log.call_args))
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi"], "LIVE")

    def test_main_survives_transient_os_error_on_state_write(self):
        orig_replace = os.replace
        replace_calls = 0
        sleep_calls = []

        def _flaky_replace(src, dst):
            nonlocal replace_calls
            replace_calls += 1
            if replace_calls == 1:
                raise OSError("No space left on device")
            return orig_replace(src, dst)

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            if len(sleep_calls) >= 2:
                raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=lambda db, oui, st: st.update({"wifi": "LIVE"})),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector, "log") as mock_log,
            mock.patch.object(rf_collector.os.path, "exists", return_value=True),
            mock.patch.object(rf_collector.os, "replace", side_effect=_flaky_replace),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(replace_calls, 2)
        self.assertEqual(len(sleep_calls), 2)
        mock_log.assert_called_once()
        self.assertIn("No space left on device", str(mock_log.call_args))
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi"], "LIVE")

    def test_main_sleep_ignores_backward_wall_clock_step(self):
        wall_now = [1700003600.0]
        mono_now = [100.0]
        sleep_calls = []

        def _wifi_poll_with_clock_step(db, oui, st):
            wall_now[0] -= 3600.0
            mono_now[0] += 2.0
            st["wifi"] = "LIVE"

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=_wifi_poll_with_clock_step),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.time, "time", side_effect=lambda: wall_now[0]),
            mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: mono_now[0]),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(sleep_calls, [rf_collector.SCAN_S - 2.0])

    def test_main_sleep_clamps_overrun_cycle_to_one_second(self):
        mono_now = [100.0]
        sleep_calls = []

        def _slow_wifi_poll(db, oui, st):
            mono_now[0] += rf_collector.SCAN_S + 10.0
            st["wifi"] = "LIVE"

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=_slow_wifi_poll),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: mono_now[0]),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(sleep_calls, [1])

    def test_main_sleep_clamps_negative_monotonic_delta_to_scan_s(self):
        mono_now = [100.0]
        sleep_calls = []

        def _backward_monotonic_wifi_poll(db, oui, st):
            mono_now[0] -= 50.0
            st["wifi"] = "LIVE"

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=_backward_monotonic_wifi_poll),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: mono_now[0]),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(sleep_calls, [rf_collector.SCAN_S])


class TestRfCollectorWpaSocketResolution(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wpa_sock_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()
        self._servers = []

    def tearDown(self):
        for srv, stop_evt, thr in self._servers:
            stop_evt.set()
            try:
                srv.close()
            except OSError:
                pass
            thr.join(timeout=2)
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_fake_wpa_server(self, sock_path, reply_text):
        import threading

        os.makedirs(os.path.dirname(sock_path), exist_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        srv.bind(sock_path)
        srv.settimeout(0.1)
        received = []
        stop_evt = threading.Event()

        def _serve():
            while not stop_evt.is_set():
                try:
                    data, addr = srv.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                received.append((data.decode("utf-8", "replace"), addr))
                if addr:
                    srv.sendto(reply_text.encode("utf-8"), addr)

        thr = threading.Thread(target=_serve, daemon=True)
        thr.start()
        self._servers.append((srv, stop_evt, thr))
        return received

    def test_no_ensure_socks_mount_or_libc_mount_in_rf_collector(self):
        self.assertFalse(hasattr(rf_collector, "ensure_socks_mount"))
        self.assertFalse(hasattr(rf_collector, "ctypes"))
        self.assertEqual(
            rf_collector.SOCK_CANDIDATES,
            (
                "/data/vendor/wifi/wpa/sockets/wlan0",
                "/data/misc/wifi/sockets/wlan0",
            ),
        )
        src_path = os.path.join(DECK_DIR, "rf_collector.py")
        with open(src_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("ensure_socks_mount", src)
        self.assertNotIn("libc.mount", src)
        self.assertNotIn("/data/local/linux/data/misc/wifi/sockets", src)

    def test_wpa_prefers_vendor_socket_and_binds_client_in_resolved_dir(self):
        vendor_dir = os.path.join(self.tmpdir, "vendor")
        legacy_dir = os.path.join(self.tmpdir, "legacy")
        vendor_sock = os.path.join(vendor_dir, "wlan0")
        legacy_sock = os.path.join(legacy_dir, "wlan0")

        vendor_rx = self._start_fake_wpa_server(vendor_sock, "VENDOR_OK\n")
        legacy_rx = self._start_fake_wpa_server(legacy_sock, "LEGACY_OK\n")

        with mock.patch.object(
            rf_collector, "SOCK_CANDIDATES", (vendor_sock, legacy_sock)
        ):
            res = rf_collector.wpa("PING")

        self.assertEqual(res, "VENDOR_OK\n")
        self.assertEqual(len(vendor_rx), 1)
        self.assertEqual(len(legacy_rx), 0)
        cmd, client_addr = vendor_rx[0]
        self.assertEqual(cmd, "PING")
        expected_client = os.path.join(vendor_dir, f"wpc_{os.getpid()}")
        self.assertEqual(client_addr, expected_client)
        self.assertFalse(os.path.exists(expected_client))

    def test_wpa_falls_back_to_legacy_socket_when_vendor_absent_or_non_socket(self):
        vendor_dir = os.path.join(self.tmpdir, "vendor_file")
        legacy_dir = os.path.join(self.tmpdir, "legacy")
        os.makedirs(vendor_dir, exist_ok=True)
        vendor_sock = os.path.join(vendor_dir, "wlan0")
        # Create a regular file (not a Unix socket) at the vendor path
        with open(vendor_sock, "w", encoding="utf-8") as fh:
            fh.write("not a socket")
        legacy_sock = os.path.join(legacy_dir, "wlan0")
        legacy_rx = self._start_fake_wpa_server(legacy_sock, "LEGACY_FALLBACK\n")

        with mock.patch.object(
            rf_collector, "SOCK_CANDIDATES", (vendor_sock, legacy_sock)
        ):
            res = rf_collector.wpa("PING")

        self.assertEqual(res, "LEGACY_FALLBACK\n")
        self.assertEqual(len(legacy_rx), 1)
        cmd, client_addr = legacy_rx[0]
        self.assertEqual(cmd, "PING")
        expected_client = os.path.join(legacy_dir, f"wpc_{os.getpid()}")
        self.assertEqual(client_addr, expected_client)
        self.assertFalse(os.path.exists(expected_client))

    def test_wpa_missing_sockets_returns_err_and_wifi_poll_falls_back_to_dumpsys(self):
        missing_vendor = os.path.join(self.tmpdir, "missing_vendor", "wlan0")
        missing_legacy = os.path.join(self.tmpdir, "missing_legacy", "wlan0")
        dumpsys_rows = [("aa:bb:cc:dd:ee:ff", 2437, -55, "FallbackAP")]
        st = {}

        with (
            mock.patch.object(
                rf_collector, "SOCK_CANDIDATES", (missing_vendor, missing_legacy)
            ),
            mock.patch.object(rf_collector, "WIFISCAN_PATHS", ()),
            mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_rows),
            mock.patch.object(rf_collector.os, "makedirs", wraps=os.makedirs) as mock_makedirs,
        ):
            res = rf_collector.wpa("SCAN_RESULTS")
            self.assertTrue(res.startswith("ERR"), f"expected ERR prefix, got {res!r}")
            rf_collector.wifi_poll(self.db, {}, st)

        mock_makedirs.assert_not_called()
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        self.assertEqual(st["wifi_networks"], 1)

    def test_main_repeated_cycles_with_no_socket_create_zero_dirs_and_zero_mounts(self):
        missing_vendor = os.path.join(self.tmpdir, "no_vendor", "wlan0")
        missing_legacy = os.path.join(self.tmpdir, "no_legacy", "wlan0")
        cycles_done = 0

        def _fake_sleep(_sec):
            nonlocal cycles_done
            cycles_done += 1
            if cycles_done >= 3:
                raise _StopMainLoop()

        spawned_threads = []
        orig_thread_cls = rf_collector.threading.Thread

        def _tracking_thread(*args, **kwargs):
            t = orig_thread_cls(*args, **kwargs)
            spawned_threads.append(t)
            return t

        with (
            mock.patch.object(
                rf_collector, "SOCK_CANDIDATES", (missing_vendor, missing_legacy)
            ),
            mock.patch.object(rf_collector, "WIFISCAN_PATHS", ()),
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.threading, "Thread", side_effect=_tracking_thread),
            mock.patch.object(rf_collector.os, "makedirs", wraps=os.makedirs) as mock_makedirs,
            mock.patch.object(rf_collector.os, "mkdir", wraps=os.mkdir) as mock_mkdir,
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()
            for t in spawned_threads:
                t.join(timeout=2)

        self.assertEqual(cycles_done, 3)
        mock_makedirs.assert_not_called()
        mock_mkdir.assert_not_called()
        self.assertFalse(os.path.exists(os.path.dirname(missing_vendor)))
        self.assertFalse(os.path.exists(os.path.dirname(missing_legacy)))
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertTrue(state["wifi"].startswith("STANDBY_CTRL_ERR"))

    def test_canonical_deck_wifi_sockets_and_lab_shim_reexports(self):
        import deck.wifi_sockets as canonical_ws
        import deck.lab.wifi_sockets as lab_ws

        for symbol in (
            "DEFAULT_VENDOR_WPA_SOCK",
            "DEFAULT_LEGACY_WPA_SOCK",
            "DEFAULT_WPA_SOCK_CANDIDATES",
            "is_unix_socket",
            "candidate_wpa_sockets",
            "resolve_wpa_socket",
            "wpa_client_socket_dir",
        ):
            self.assertTrue(
                hasattr(canonical_ws, symbol),
                f"deck.wifi_sockets missing {symbol}",
            )
            self.assertTrue(
                hasattr(lab_ws, symbol),
                f"deck.lab.wifi_sockets shim missing {symbol}",
            )
            self.assertIs(
                getattr(lab_ws, symbol),
                getattr(canonical_ws, symbol),
                f"deck.lab.wifi_sockets.{symbol} must re-export deck.wifi_sockets.{symbol}",
            )

        self.assertEqual(
            canonical_ws.wpa_client_socket_dir("/data/vendor/wifi/wpa/sockets/wlan0"),
            "/data/vendor/wifi/wpa/sockets",
        )
        self.assertEqual(
            canonical_ws.wpa_client_socket_dir("wlan0"),
            "/tmp",
        )
        self.assertIs(rf_collector.resolve_wpa_socket, canonical_ws.resolve_wpa_socket)
        self.assertIs(rf_collector.wpa_client_socket_dir, canonical_ws.wpa_client_socket_dir)

        src_path = os.path.join(DECK_DIR, "rf_collector.py")
        with open(src_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("from deck.wifi_sockets import", src)
        self.assertNotIn("lab.wifi_sockets", src)


class TestFreqToChanAndMultiBandChannels(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="freq_to_chan_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.db = sqlite3.connect(self.db_path)
        self.db.executescript(
            """
            CREATE TABLE wifi(
                bssid TEXT,
                ssid TEXT,
                chan INT,
                mhz INT,
                rssi INT,
                cipher TEXT,
                vendor TEXT,
                first REAL,
                last REAL,
                node_id TEXT DEFAULT 'local',
                PRIMARY KEY (node_id, bssid)
            );
            CREATE TABLE events(
                ts REAL,
                src TEXT,
                kind TEXT,
                data TEXT,
                node_id TEXT DEFAULT 'local'
            );
            CREATE TABLE rssi_hist(
                key TEXT,
                ts REAL,
                v INT,
                node_id TEXT DEFAULT 'local'
            );
            """
        )
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_freq_to_chan_all_bands_and_gaps(self):
        cases = [
            # 2.4 GHz
            (2412, 1),
            (2437, 6),
            (2472, 13),
            (2484, 14),
            # 4.9 GHz
            (4900, 180),
            (4920, 184),
            (4999, 199),
            # 5 GHz
            (5000, 0),
            (5180, 36),
            (5885, 177),
            (5925, 185),
            # 6 GHz
            (5935, 2),
            (5955, 1),
            (6505, 111),
            (7115, 233),
            # Band gaps and out-of-range / invalid values -> 0
            (2400, 0),
            (2411, 0),
            (2473, 0),
            (2483, 0),
            (2485, 0),
            (4899, 0),
            (5926, 0),
            (5934, 0),
            (5936, 0),
            (5954, 0),
            (7116, 0),
            (7125, 0),
            (0, 0),
            (-2412, 0),
            (None, 0),
            ("bad", 0),
            (True, 0),
        ]
        for mhz, expected in cases:
            with self.subTest(mhz=mhz):
                self.assertEqual(rf_collector.freq_to_chan(mhz), expected)

    def test_wifi_poll_dumpsys_multiband_channels(self):
        dumpsys_rows = [
            ("aa:bb:cc:22:01:01", 5935, -54, "Lab6E_Ch2"),
            ("aa:bb:cc:22:01:02", 5955, -52, "Lab6E_Ch1"),
            ("aa:bb:cc:22:01:03", 7115, -58, "Lab6E_Ch233"),
            ("aa:bb:cc:22:01:04", 4920, -60, "Lab49_Ch184"),
        ]
        st = {}
        with (
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_rows),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        rows = dict(
            self.db.execute("SELECT bssid, chan FROM wifi").fetchall()
        )
        self.assertEqual(
            rows,
            {
                "aa:bb:cc:22:01:01": 2,
                "aa:bb:cc:22:01:02": 1,
                "aa:bb:cc:22:01:03": 233,
                "aa:bb:cc:22:01:04": 184,
            },
        )

    def test_wifi_poll_wpa_supplicant_multiband_channels(self):
        scan_results = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:22:02:01\t5935\t-54\t[WPA3-SAE]\tWpa6E_Ch2\n"
            "aa:bb:cc:22:02:02\t5955\t-52\t[WPA3-SAE]\tWpa6E_Ch1\n"
            "aa:bb:cc:22:02:03\t7115\t-58\t[WPA3-SAE]\tWpa6E_Ch233\n"
            "aa:bb:cc:22:02:04\t4920\t-60\t[WPA2-PSK]\tWpa49_Ch184\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_results):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 4)
        rows = dict(
            self.db.execute("SELECT bssid, chan FROM wifi").fetchall()
        )
        self.assertEqual(
            rows,
            {
                "aa:bb:cc:22:02:01": 2,
                "aa:bb:cc:22:02:02": 1,
                "aa:bb:cc:22:02:03": 233,
                "aa:bb:cc:22:02:04": 184,
            },
        )

    def test_fleet_ingest_wifi_chan_fallback_multiband(self):
        fleet_db_path = os.path.join(self.tmpdir, "fleet_rf.db")
        now_ts = 1_750_000_000.0
        payload = {
            "node_id": "scout-6e",
            "role": "sensor",
            "ts": now_ts,
            "wifi": [
                {"bssid": "aa:bb:cc:33:01:01", "ssid": "Net24", "mhz": 2437, "rssi": -61},
                {"bssid": "aa:bb:cc:33:01:02", "ssid": "Net49", "mhz": 4920, "rssi": -60},
                {"bssid": "aa:bb:cc:33:01:03", "ssid": "Net50", "mhz": 5180, "rssi": -55},
                {"bssid": "aa:bb:cc:33:01:04", "ssid": "Net6E_2", "mhz": 5935, "rssi": -54},
                {"bssid": "aa:bb:cc:33:01:05", "ssid": "Net6E_1", "mhz": 5955, "rssi": -52},
                {"bssid": "aa:bb:cc:33:01:06", "ssid": "Net6E_233", "mhz": 7115, "rssi": -58},
            ],
        }
        with mock.patch.object(deck_server, "RFDB", fleet_db_path):
            res = deck_server.fleet_ingest(payload, now=now_ts)

        self.assertTrue(res["ok"])
        conn = sqlite3.connect(fleet_db_path)
        try:
            rows = dict(
                conn.execute(
                    "SELECT bssid, chan FROM wifi WHERE node_id=?",
                    ("scout-6e",),
                ).fetchall()
            )
        finally:
            conn.close()

        self.assertEqual(
            rows,
            {
                "aa:bb:cc:33:01:01": 6,
                "aa:bb:cc:33:01:02": 184,
                "aa:bb:cc:33:01:03": 36,
                "aa:bb:cc:33:01:04": 2,
                "aa:bb:cc:33:01:05": 1,
                "aa:bb:cc:33:01:06": 233,
            },
        )


class TestWifiIngestionUnificationAndParity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wifi_parity_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.scan_path = os.path.join(self.tmpdir, "wifi_scan.json")
        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        rf_collector.DB = self.db_path
        rf_collector.WIFISCAN_PATHS = (self.scan_path,)
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_scan(self, payload):
        with open(self.scan_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    def test_wifiscan_normalizes_millisecond_ts_dedups_without_db_writes_and_expires(self):
        scan_ts_s = 1_750_000_000.0
        scan_ts_ms = int(scan_ts_s * 1000)
        self._write_scan(
            {
                "ts": scan_ts_ms,
                "rows": [
                    ["MsLab5G", "aa:bb:cc:44:00:01", -55, 0, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            }
        )

        st1 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts_s + 5.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st1))

        self.assertEqual(st1["wifi"], "LIVE")
        self.assertEqual(st1["wifi_networks"], 1)
        self.assertEqual(st1["wifi_src"], "wifiscan")
        self.assertTrue(st1["wifi_5ghz_seen"])

        row = self.db.execute(
            "SELECT ssid, chan, mhz, rssi, first, last FROM wifi WHERE bssid=?",
            ("aa:bb:cc:44:00:01",),
        ).fetchone()
        # chan=0 in wifiscan row derives channel 36 from 5180 MHz
        self.assertEqual(row, ("MsLab5G", 36, 5180, -55, scan_ts_s, scan_ts_s))
        hist = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:44:00:01",),
        ).fetchall()
        self.assertEqual(hist, [("w:aa:bb:cc:44:00:01", scan_ts_s, -55.0)])

        # Deduplicated poll must not write or commit to SQLite, while preserving wifi_5ghz_seen
        class _NoWriteDB:
            def __init__(self, inner):
                self._inner = inner
                self.writes = 0
                self.commits = 0

            def execute(self, sql, *args):
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
                    self.writes += 1
                return self._inner.execute(sql, *args)

            def commit(self):
                self.commits += 1
                return self._inner.commit()

        spy_db = _NoWriteDB(self.db)
        st2 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts_s + 30.0):
            self.assertTrue(rf_collector.wifiscan_poll(spy_db, self.oui, st2))
        self.assertEqual(spy_db.writes, 0)
        self.assertEqual(spy_db.commits, 0)
        self.assertEqual(st2["wifi"], "LIVE")
        self.assertEqual(st2["wifi_networks"], 1)
        self.assertEqual(st2["wifi_src"], "wifiscan")
        self.assertTrue(st2["wifi_5ghz_seen"])

        # Stale millisecond timestamp (>120s old) is rejected
        st3 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts_s + 121.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st3))
        self.assertEqual(st3, {})

    def test_wifiscan_5ghz_seen_false_for_24ghz_only_and_derives_missing_chan(self):
        scan_ts = 1_750_000_000.0
        self._write_scan(
            {
                "ts": scan_ts,
                "rows": [
                    ["Lab24", "aa:bb:cc:44:00:02", -62, None, 2437, "[ESS]"],
                ],
            }
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertFalse(st["wifi_5ghz_seen"])
        chan = self.db.execute(
            "SELECT chan FROM wifi WHERE bssid=?", ("aa:bb:cc:44:00:02",)
        ).fetchone()[0]
        self.assertEqual(chan, 6)

    def test_wifiscan_corrupt_json_and_non_finite_ts_fail_safely(self):
        for raw_text in (
            "{not valid json",
            '{"ts": NaN, "rows": [["AP", "aa:bb:cc:44:00:03", -55, 6, 2437, "[ESS]"]]}',
            '{"ts": Infinity, "rows": [["AP", "aa:bb:cc:44:00:03", -55, 6, 2437, "[ESS]"]]}',
            '{"ts": -Infinity, "rows": [["AP", "aa:bb:cc:44:00:03", -55, 6, 2437, "[ESS]"]]}',
        ):
            with open(self.scan_path, "w", encoding="utf-8") as fh:
                fh.write(raw_text)
            st = {}
            with mock.patch.object(rf_collector.time, "time", return_value=1_750_000_000.0):
                self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st), msg=raw_text)
            self.assertEqual(st, {}, msg=raw_text)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)

    def test_cross_source_parity_first_sighting_hidden_ssid_and_5ghz_flag(self):
        t0 = 1_750_000_000.0
        sources = ("wifiscan", "wpa_ctrl", "dumpsys")
        results = {}

        for src in sources:
            db_path = os.path.join(self.tmpdir, f"{src}.db")
            orig_db = rf_collector.DB
            rf_collector.DB = db_path
            rf_collector.HIST_T.clear()
            rf_collector.WIFISCAN_LAST.clear()
            conn = rf_collector.db_init()
            st = {}
            try:
                if src == "wifiscan":
                    self._write_scan(
                        {
                            "ts": t0,
                            "rows": [
                                ["", "AA:BB:CC:55:00:01", -60, 0, 2437, "[WPA2-PSK-CCMP][ESS]"],
                                [None, "AA:BB:CC:55:00:02", -52, 0, 5180, "[WPA2-PSK-CCMP][ESS]"],
                            ],
                        }
                    )
                    with mock.patch.object(rf_collector.time, "time", return_value=t0 + 1.0):
                        rf_collector.wifi_poll(conn, self.oui, st)
                elif src == "wpa_ctrl":
                    scan_out = (
                        "bssid / frequency / signal level / flags / ssid\n"
                        "AA:BB:CC:55:00:01\t2437\t-60\t[WPA2-PSK-CCMP][ESS]\t\n"
                        "AA:BB:CC:55:00:02\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\t   \n"
                    )
                    with (
                        mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
                        mock.patch.object(rf_collector, "wpa", return_value=scan_out),
                        mock.patch.object(rf_collector.time, "time", return_value=t0),
                    ):
                        rf_collector.wifi_poll(conn, self.oui, st)
                else:
                    dumpsys_rows = [
                        ("AA:BB:CC:55:00:01", 2437, -60, ""),
                        ("AA:BB:CC:55:00:02", 5180, -52, None),
                    ]
                    with (
                        mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
                        mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"),
                        mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_rows),
                        mock.patch.object(rf_collector.time, "time", return_value=t0),
                    ):
                        rf_collector.wifi_poll(conn, self.oui, st)

                wifi_rows = conn.execute(
                    "SELECT bssid, ssid, chan, mhz, rssi, vendor, first, last FROM wifi ORDER BY bssid"
                ).fetchall()
                event_rows = conn.execute(
                    "SELECT ts, src, kind, data FROM events ORDER BY data"
                ).fetchall()
                hist_rows = conn.execute(
                    "SELECT key, ts, v FROM rssi_hist ORDER BY key"
                ).fetchall()
                results[src] = (wifi_rows, event_rows, hist_rows, st)
            finally:
                conn.close()
                rf_collector.DB = orig_db

        expected_wifi = [
            ("aa:bb:cc:55:00:01", "<hidden>", 6, 2437, -60, "LabVendor", t0, t0),
            ("aa:bb:cc:55:00:02", "<hidden>", 36, 5180, -52, "LabVendor", t0, t0),
        ]
        expected_events = [
            (t0, "wifi", "new_bss", "aa:bb:cc:55:00:01 <hidden>"),
            (t0, "wifi", "new_bss", "aa:bb:cc:55:00:02 <hidden>"),
        ]
        expected_hist = [
            ("w:aa:bb:cc:55:00:01", t0, -60.0),
            ("w:aa:bb:cc:55:00:02", t0, -52.0),
        ]

        for src in sources:
            wifi_rows, event_rows, hist_rows, st = results[src]
            self.assertEqual(wifi_rows, expected_wifi, msg=src)
            self.assertEqual(event_rows, expected_events, msg=src)
            self.assertEqual(hist_rows, expected_hist, msg=src)
            self.assertEqual(st["wifi"], "LIVE", msg=src)
            self.assertEqual(st["wifi_networks"], 2, msg=src)
            self.assertTrue(st["wifi_5ghz_seen"], msg=src)

        self.assertEqual(results["wifiscan"][3]["wifi_src"], "wifiscan")
        self.assertEqual(results["dumpsys"][3]["wifi_src"], "dumpsys")
        self.assertNotIn("wifi_src", results["wpa_ctrl"][3])

    def test_cross_source_cipher_update_semantics(self):
        t0 = 1_750_000_000.0
        # 1. Seed via wpa_ctrl with WPA2 cipher
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:66:00:01\t5180\t-60\t[WPA2-PSK-CCMP][ESS]\tCipherAP\n"
        )
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value=scan_out),
            mock.patch.object(rf_collector.time, "time", return_value=t0),
        ):
            rf_collector.wifi_poll(self.db, self.oui, {})

        # 2. Update via dumpsys must NOT clobber known cipher with "?"
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("aa:bb:cc:66:00:01", 5180, -55, "CipherAP")],
            ),
            mock.patch.object(rf_collector.time, "time", return_value=t0 + 65.0),
        ):
            rf_collector.wifi_poll(self.db, self.oui, {})
        cipher = self.db.execute(
            "SELECT cipher FROM wifi WHERE bssid=?", ("aa:bb:cc:66:00:01",)
        ).fetchone()[0]
        self.assertEqual(cipher, "[WPA2-PSK-CCMP][ESS]")

        # 3. Update via wifiscan DOES update cipher
        self._write_scan(
            {
                "ts": t0 + 130.0,
                "rows": [
                    ["CipherAP", "aa:bb:cc:66:00:01", -50, 36, 5180, "[WPA3-SAE][ESS]"],
                ],
            }
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 131.0):
            rf_collector.wifi_poll(self.db, self.oui, {})
        cipher_after = self.db.execute(
            "SELECT cipher FROM wifi WHERE bssid=?", ("aa:bb:cc:66:00:01",)
        ).fetchone()[0]
        self.assertEqual(cipher_after, "[WPA3-SAE][ESS]")


if __name__ == "__main__":
    unittest.main()
