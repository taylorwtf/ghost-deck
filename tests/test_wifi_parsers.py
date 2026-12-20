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


class TestRfCollectorWifiScanPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wifiscan_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_scan(self, name, payload):
        path = os.path.join(self.tmpdir, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return path

    def test_first_sighting_records_rssi_hist_and_5ghz_status(self):
        t1 = 1_750_000_000.0
        scan_path = self._write_scan(
            "scan.json",
            {
                "ts": t1 - 5.0,
                "rows": [
                    ["MyLab5G", "aa:bb:cc:dd:ee:ff", -52, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            },
        )
        rf_collector.WIFISCAN_PATHS = (scan_path,)
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t1):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertEqual(st["wifi_src"], "wifiscan")
        self.assertTrue(st["wifi_5ghz_seen"])

        row = self.db.execute(
            "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor FROM wifi WHERE bssid=?",
            ("aa:bb:cc:dd:ee:ff",),
        ).fetchone()
        self.assertEqual(
            row,
            ("aa:bb:cc:dd:ee:ff", "MyLab5G", 36, 5180, -52, "[WPA2-PSK-CCMP][ESS]", "LabVendor"),
        )
        hist = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:dd:ee:ff",),
        ).fetchall()
        self.assertEqual(hist, [("w:aa:bb:cc:dd:ee:ff", t1, -52.0)])
        ev = self.db.execute(
            "SELECT src, kind, data FROM events WHERE src='wifi'"
        ).fetchall()
        self.assertEqual(ev, [("wifi", "new_bss", "aa:bb:cc:dd:ee:ff MyLab5G")])

        # Immediate repeat within 60s updates wifi but throttles rssi_hist
        self._write_scan(
            "scan.json",
            {
                "ts": t1 + 10.0,
                "rows": [
                    ["MyLab5G", "aa:bb:cc:dd:ee:ff", -48, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                ],
            },
        )
        with mock.patch.object(rf_collector.time, "time", return_value=t1 + 15.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        hist_after = self.db.execute(
            "SELECT key, ts, v FROM rssi_hist WHERE key=?",
            ("w:aa:bb:cc:dd:ee:ff",),
        ).fetchall()
        self.assertEqual(hist_after, [("w:aa:bb:cc:dd:ee:ff", t1, -52.0)])

    def test_hidden_ssid_and_caps_normalization_and_2ghz_flag(self):
        t1 = 1_750_000_000.0
        scan_path = self._write_scan(
            "scan.json",
            {
                "ts": t1 - 1.0,
                "rows": [
                    [None, "11:22:33:44:55:66", -65, 6, 2437, None],
                    ["", "22:33:44:55:66:77", -70, 1, 2412, ""],
                    ["   ", "33:44:55:66:77:88", -72, 11, 2462, "   "],
                    [12345, "44:55:66:77:88:99", -60, 6, 2437, 999],
                    ["TrimAP", "55:66:77:88:99:aa", -58, 1, 2412],
                ],
            },
        )
        rf_collector.WIFISCAN_PATHS = (scan_path,)
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t1):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi_networks"], 5)
        self.assertFalse(st["wifi_5ghz_seen"])
        rows = {
            r[0]: (r[1], r[2])
            for r in self.db.execute("SELECT bssid, ssid, cipher FROM wifi").fetchall()
        }
        self.assertEqual(rows["11:22:33:44:55:66"], ("<hidden>", "?"))
        self.assertEqual(rows["22:33:44:55:66:77"], ("<hidden>", "?"))
        self.assertEqual(rows["33:44:55:66:77:88"], ("<hidden>", "?"))
        self.assertEqual(rows["44:55:66:77:88:99"], ("<hidden>", "?"))
        self.assertEqual(rows["55:66:77:88:99:aa"], ("TrimAP", "?"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 5)

    def test_malformed_payloads_skip_cleanly_and_fall_back_to_wpa_ctrl(self):
        t1 = 1_750_000_000.0
        bad_payloads = [
            [],
            None,
            "not-a-dict",
            {"ts": None, "rows": [["AP", "aa:bb:cc:dd:ee:ff", -50, 36, 5180, "[ESS]"]]},
            {"ts": True, "rows": [["AP", "aa:bb:cc:dd:ee:ff", -50, 36, 5180, "[ESS]"]]},
            {"ts": "1750000000", "rows": [["AP", "aa:bb:cc:dd:ee:ff", -50, 36, 5180, "[ESS]"]]},
            {"ts": t1 - 200.0, "rows": [["AP", "aa:bb:cc:dd:ee:ff", -50, 36, 5180, "[ESS]"]]},
            {"ts": t1, "rows": None},
            {"ts": t1, "rows": "not-a-list"},
            {"ts": t1, "rows": []},
            # Zero valid rows must not commit or return True
            {
                "ts": t1,
                "rows": [
                    "not-a-row",
                    {"bssid": "aa:bb:cc:dd:ee:ff"},
                    ["short", "aa:bb:cc:dd:ee:ff", -50],
                    ["BadBssid", None, -50, 6, 2437, "[ESS]"],
                    ["NoColon", "aabbccddeeff", -50, 6, 2437, "[ESS]"],
                    ["BoolLvl", "aa:bb:cc:dd:ee:ff", True, 6, 2437, "[ESS]"],
                    ["StrChan", "aa:bb:cc:dd:ee:ff", -50, "6", 2437, "[ESS]"],
                    ["NullMhz", "aa:bb:cc:dd:ee:ff", -50, 6, None, "[ESS]"],
                ],
            },
        ]
        wpa_scan = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tFallbackWpaAP\n"
        )
        for idx, payload in enumerate(bad_payloads):
            scan_path = self._write_scan(f"bad_{idx}.json", payload)
            rf_collector.WIFISCAN_PATHS = (scan_path,)
            st = {}
            with (
                mock.patch.object(rf_collector.time, "time", return_value=t1),
                mock.patch.object(rf_collector, "wpa", return_value=wpa_scan) as mock_wpa,
            ):
                rf_collector.wifi_poll(self.db, self.oui, st)
            mock_wpa.assert_called_once_with("SCAN_RESULTS")
            self.assertEqual(st["wifi"], "LIVE")
            self.assertNotEqual(st.get("wifi_src"), "wifiscan")

    def test_mixed_valid_and_invalid_rows_and_second_path_fallback(self):
        t1 = 1_750_000_000.0
        bad_first = self._write_scan("first.json", [])
        mixed_second = self._write_scan(
            "second.json",
            {
                "ts": t1 - 2.0,
                "rows": [
                    None,
                    ["BadLvl", "11:11:11:11:11:11", "bad", 6, 2437, "[ESS]"],
                    ["BadBssid", 123, -60, 6, 2437, "[ESS]"],
                    [None, "aa:bb:cc:dd:ee:ff", -53, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
                    ["Valid2G", "66:77:88:99:aa:bb", -64, 6, 2437, "[ESS]"],
                ],
            },
        )
        rf_collector.WIFISCAN_PATHS = (bad_first, mixed_second)
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t1):
            ok = rf_collector.wifiscan_poll(self.db, self.oui, st)

        self.assertTrue(ok)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "wifiscan")
        self.assertEqual(st["wifi_networks"], 2)
        self.assertTrue(st["wifi_5ghz_seen"])
        bssids = sorted(
            r[0] for r in self.db.execute("SELECT bssid FROM wifi").fetchall()
        )
        self.assertEqual(bssids, ["66:77:88:99:aa:bb", "aa:bb:cc:dd:ee:ff"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 2)


class TestRfCollectorWpaChunking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wpa_chunk_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_wpa_with_chunks(self, recv_side_effect):
        fake_sock = mock.MagicMock()
        fake_sock.recv.side_effect = recv_side_effect
        with (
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
            mock.patch.object(rf_collector, "ensure_socks_mount"),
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
            mock.patch.object(rf_collector, "ensure_socks_mount"),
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


if __name__ == "__main__":
    unittest.main()
