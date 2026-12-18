#!/usr/bin/env python3
"""Unit tests for deck/rf_collector.py SCAN_RESULTS parsing and collector guards."""

import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector


HEADER = "bssid / frequency / signal level / flags / ssid"


class RfCollectorTestBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "rf.db")
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "Acme Wireless", "112233": "TestCorp"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.HIST_T.clear()
        self._tmpdir.cleanup()


class TestScanResultsParsing(RfCollectorTestBase):
    def test_standard_five_column_rows_and_first_sighting_history(self):
        scan = "\n".join([
            HEADER,
            "aa:bb:cc:dd:ee:ff\t2437\t-52\t[WPA2-PSK-CCMP][ESS]\tOfficeNet",
            "11:22:33:44:55:66\t5180\t-68\t[WPA2-PSK-CCMP+TKIP][ESS]\tLab5G",
        ])
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 2)
        self.assertTrue(st["wifi_5ghz_seen"])

        rows = {
            r[0]: r
            for r in self.db.execute(
                "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor FROM wifi"
            ).fetchall()
        }
        self.assertEqual(
            rows["aa:bb:cc:dd:ee:ff"],
            ("aa:bb:cc:dd:ee:ff", "OfficeNet", 6, 2437, -52, "[WPA2-PSK-CCMP][ESS]", "Acme Wireless"),
        )
        self.assertEqual(
            rows["11:22:33:44:55:66"],
            ("11:22:33:44:55:66", "Lab5G", 36, 5180, -68, "[WPA2-PSK-CCMP+TKIP][ESS]", "TestCorp"),
        )

        # First-sighting RSSI history recorded for both new BSSIDs
        hist = {
            r[0]: r[1]
            for r in self.db.execute("SELECT key, v FROM rssi_hist").fetchall()
        }
        self.assertEqual(hist["w:aa:bb:cc:dd:ee:ff"], -52.0)
        self.assertEqual(hist["w:11:22:33:44:55:66"], -68.0)

        # Events recorded for both new BSSIDs
        events = self.db.execute("SELECT src, kind, data FROM events").fetchall()
        self.assertEqual(len(events), 2)

    def test_hidden_four_column_and_empty_ssid(self):
        scan = "\n".join([
            HEADER,
            "aa:bb:cc:00:00:01\t2412\t-75\t[WPA2-PSK-CCMP][ESS]",
            "aa:bb:cc:00:00:02\t2462\t-80\t[ESS]\t",
            "aa:bb:cc:00:00:03\t2484\t-81\t   \t   ",
        ])
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 3)
        self.assertFalse(st["wifi_5ghz_seen"])

        rows = {
            r[0]: (r[1], r[2], r[3], r[4])
            for r in self.db.execute(
                "SELECT bssid, ssid, chan, rssi, cipher FROM wifi"
            ).fetchall()
        }
        self.assertEqual(rows["aa:bb:cc:00:00:01"], ("<hidden>", 1, -75, "[WPA2-PSK-CCMP][ESS]"))
        self.assertEqual(rows["aa:bb:cc:00:00:02"], ("<hidden>", 11, -80, "[ESS]"))
        self.assertEqual(rows["aa:bb:cc:00:00:03"], ("<hidden>", 14, -81, "?"))

    def test_multi_word_ssid_and_ssid_with_tabs_or_fail_substring(self):
        scan = "\n".join([
            HEADER,
            "aa:bb:cc:11:22:33\t5200\t-49\t[WPA2-PSK-CCMP][ESS]\tCoffee Shop Guest WiFi",
            "aa:bb:cc:11:22:44\t2437\t-61\t[WPA2-PSK-CCMP][ESS]\tFAILSAFE\tBackup Net",
        ])
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 2)
        rows = dict(self.db.execute("SELECT bssid, ssid FROM wifi").fetchall())
        self.assertEqual(rows["aa:bb:cc:11:22:33"], "Coffee Shop Guest WiFi")
        self.assertEqual(rows["aa:bb:cc:11:22:44"], "FAILSAFE\tBackup Net")

    def test_malformed_lines_and_numeric_fields_skipped_without_aborting(self):
        scan = "\n".join([
            HEADER,
            "too_few_cols\t2437\t-50",
            "aa:bb:cc:00:00:10\tNOT_A_FREQ\t-55\t[ESS]\tBadFreq",
            "aa:bb:cc:00:00:11\t2437\t[WPA2-PSK-CCMP][ESS]\t-55\tSwappedCols",
            "\t2437\t-55\t[ESS]\tEmptyBssid",
            "aa:bb:cc:00:00:12\t2437\t-58\t[WPA2-PSK-CCMP][ESS]\tValid AP",
        ])
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)
        rows = self.db.execute("SELECT bssid, ssid, rssi FROM wifi").fetchall()
        self.assertEqual(rows, [("aa:bb:cc:00:00:12", "Valid AP", -58)])

    def test_header_only_scan_results_stays_live_with_zero_networks(self):
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=HEADER + "\n"):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 0)
        self.assertFalse(st["wifi_5ghz_seen"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 0)


class TestDumpsysFallback(RfCollectorTestBase):
    def test_dumpsys_bss_preserves_multi_word_ssids_and_hidden(self):
        sample = "\n".join([
            "Latest scan results:",
            "  BSSID              Frequency      RSSI           Age(sec)     SSID                                 Flags",
            "  aa:bb:cc:dd:ee:01  2437           -52            1.200        My Home WiFi                         [WPA2-PSK-CCMP][ESS]",
            "  aa:bb:cc:dd:ee:02  5180           -64            2.100        Guest Network Floor 2",
            "  aa:bb:cc:dd:ee:03  2412           -77            3.500        [WPA2-PSK-CCMP][ESS]",
            "  aa:bb:cc:dd:ee:04  2462           -82            4.000",
            "",
            "End of table",
        ])
        fake_proc = mock.Mock(stdout=sample.encode("utf-8"))
        with mock.patch.object(rf_collector.subprocess, "run", return_value=fake_proc):
            rows = rf_collector.dumpsys_bss()

        self.assertEqual(
            rows,
            [
                ("aa:bb:cc:dd:ee:01", 2437, -52, "My Home WiFi"),
                ("aa:bb:cc:dd:ee:02", 5180, -64, "Guest Network Floor 2"),
                ("aa:bb:cc:dd:ee:03", 2412, -77, "<hidden>"),
                ("aa:bb:cc:dd:ee:04", 2462, -82, "<hidden>"),
            ],
        )

    def test_dumpsys_fallback_records_first_sighting_history(self):
        st = {}
        fallback_rows = [("aa:bb:cc:dd:ee:01", 2437, -54, "My Home WiFi")]
        with mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=fallback_rows):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        self.assertEqual(st["wifi_networks"], 1)

        hist = self.db.execute("SELECT key, v FROM rssi_hist").fetchall()
        self.assertEqual(hist, [("w:aa:bb:cc:dd:ee:01", -54.0)])


class TestWpaDatagramBuffering(unittest.TestCase):
    def test_large_wpa_reply_over_unix_dgram_no_split_no_timeout_stall(self):
        # Build a >8 KB SCAN_RESULTS payload (well above the old 4096-byte buffer)
        lines = [HEADER]
        for i in range(150):
            lines.append(
                f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}\t2437\t{-40 - (i % 40)}\t"
                f"[WPA2-PSK-CCMP][ESS]\tAccess Point Number {i:03d}"
            )
        payload = "\n".join(lines) + "\n"
        self.assertGreater(len(payload.encode("utf-8")), 8192)

        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = os.path.join(tmpdir, "wlan0")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            srv.bind(sock_path)
            srv.settimeout(5)

            def serve_one():
                try:
                    data, addr = srv.recvfrom(4096)
                    if data == b"SCAN_RESULTS":
                        srv.sendto(payload.encode("utf-8"), addr)
                finally:
                    srv.close()

            t = threading.Thread(target=serve_one, daemon=True)
            t.start()

            orig_sock = rf_collector.SOCK
            try:
                rf_collector.SOCK = sock_path
                t0 = time.monotonic()
                resp = rf_collector.wpa("SCAN_RESULTS")
                elapsed = time.monotonic() - t0
            finally:
                rf_collector.SOCK = orig_sock
                t.join(timeout=2)

        self.assertEqual(resp, payload)
        # Must exit after single complete datagram without waiting for the 4-second timeout
        self.assertLess(elapsed, 2.0)

    def test_multi_chunk_reads_join_without_inserting_newline(self):
        chunk1 = ("a" * 65536).encode("utf-8")
        chunk2 = b"tail_of_row\n"
        fake_sock = mock.MagicMock()
        fake_sock.recv.side_effect = [chunk1, chunk2]

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_sock = rf_collector.SOCK
            rf_collector.SOCK = os.path.join(tmpdir, "wlan0")
            try:
                with mock.patch.object(rf_collector.socket, "socket", return_value=fake_sock), \
                     mock.patch.object(rf_collector.os, "chmod"):
                    resp = rf_collector.wpa("SCAN_RESULTS")
            finally:
                rf_collector.SOCK = orig_sock

        self.assertEqual(resp, "a" * 65536 + "tail_of_row\n")
        self.assertEqual(fake_sock.recv.call_args_list[0][0], (65536,))
        self.assertEqual(fake_sock.recv.call_args_list[1][0], (65536,))


class TestMainLoopGuard(RfCollectorTestBase):
    def test_main_continues_usb_and_lte_when_wifi_poll_raises(self):
        out_path = os.path.join(self._tmpdir.name, "deck_state.json")
        usb_called = []
        lte_called = []
        logged = []

        def fake_usb(db, st):
            usb_called.append(True)
            st["rtl_sdr"] = "STANDBY_NOT_PRESENT"

        def fake_lte(db, st):
            lte_called.append(True)
            st["lte"] = "UNAVAILABLE"

        class StopLoop(BaseException):
            pass

        orig_out = rf_collector.OUT
        rf_collector.OUT = out_path
        try:
            with mock.patch.object(rf_collector, "db_init", return_value=self.db), \
                 mock.patch.object(rf_collector, "load_oui", return_value=self.oui), \
                 mock.patch.object(rf_collector, "ensure_socks_mount"), \
                 mock.patch.object(rf_collector, "wpa", return_value="OK"), \
                 mock.patch.object(rf_collector, "wifi_poll", side_effect=ValueError("boom")), \
                 mock.patch.object(rf_collector, "usb_poll", side_effect=fake_usb), \
                 mock.patch.object(rf_collector, "lte_poll", side_effect=fake_lte), \
                 mock.patch.object(rf_collector, "log", side_effect=lambda *a: logged.append(a)), \
                 mock.patch.object(rf_collector.time, "sleep", side_effect=StopLoop):
                with self.assertRaises(StopLoop):
                    rf_collector.main()
        finally:
            rf_collector.OUT = orig_out

        self.assertEqual(len(usb_called), 1)
        self.assertEqual(len(lte_called), 1)
        self.assertTrue(any("wifi_poll error:" in " ".join(map(str, entry)) for entry in logged))

        with open(out_path) as f:
            state = json.load(f)
        self.assertTrue(state["wifi"].startswith("ERR"))
        self.assertEqual(state["rtl_sdr"], "STANDBY_NOT_PRESENT")
        self.assertEqual(state["lte"], "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
