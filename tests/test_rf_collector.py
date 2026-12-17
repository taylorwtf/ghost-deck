#!/usr/bin/env python3
"""Unit tests for deck/rf_collector.py with mocked hardware and temporary SQLite DB."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402


class TestRfCollector(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_rf_collector_")
        self._orig = {
            "DB": rf_collector.DB,
            "OUI": rf_collector.OUI,
            "LTE_STATE": rf_collector.LTE_STATE,
            "SIDE": rf_collector.SIDE,
            "HIST_T": dict(rf_collector.HIST_T),
        }
        rf_collector.DB = os.path.join(self.tmpdir, "rf.db")
        rf_collector.OUI = os.path.join(self.tmpdir, "oui.txt")
        rf_collector.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_collector.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig["DB"]
        rf_collector.OUI = self._orig["OUI"]
        rf_collector.LTE_STATE = self._orig["LTE_STATE"]
        rf_collector.SIDE = self._orig["SIDE"]
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig["HIST_T"])
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_db_init_creates_expected_tables_in_wal_mode(self):
        mode = self.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        tables = {
            r[0]
            for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for expected in ("wifi", "events", "cells", "rssi_hist", "watch", "notes", "gnss"):
            self.assertIn(expected, tables)

    def test_load_oui_parses_and_handles_missing(self):
        self.assertEqual(rf_collector.load_oui(), {})
        with open(rf_collector.OUI, "w", encoding="utf-8") as fh:
            fh.write(
                "# Comment line\n"
                "\n"
                "aa-bb-cc (hex) Acme Wireless Corp\n"
                "112233 ShortVendor\n"
            )
        oui = rf_collector.load_oui()
        self.assertEqual(oui["AABBCC"], "Acme Wireless Corp")
        self.assertEqual(oui["112233"], "ShortVendor")

    def test_dumpsys_bss_parses_table_and_handles_error(self):
        sample = (
            "Latest scan results:\n"
            "    BSSID              Frequency  RSSI    Age      SSID                                 Flags\n"
            "  aa:bb:cc:11:22:33       2412    -52    1.2s   Corp Guest WiFi    [WPA2-PSK-CCMP]\n"
            "  11:22:33:44:55:66       5180    -67    2.0s   [ESS]\n"
            "  bad:mac:row             notint  -70    2.0s   Ignored            [ESS]\n"
            "End of scan results\n"
        )
        fake_res = mock.Mock(stdout=sample.encode("utf-8"))
        with mock.patch.object(rf_collector.subprocess, "run", return_value=fake_res):
            rows = rf_collector.dumpsys_bss()
        self.assertEqual(
            rows,
            [
                ("aa:bb:cc:11:22:33", 2412, -52, "Corp Guest WiFi"),
                ("11:22:33:44:55:66", 5180, -67, "<hidden>"),
            ],
        )

        with mock.patch.object(rf_collector.subprocess, "run", side_effect=OSError("no sh")):
            self.assertEqual(rf_collector.dumpsys_bss(), [])

    def test_hist_add_throttles_per_key_60s(self):
        rf_collector.hist_add(self.db, "w:aa:bb:cc:00:00:01", -50, 1000.0)
        rf_collector.hist_add(self.db, "w:aa:bb:cc:00:00:01", -52, 1030.0)  # skipped
        rf_collector.hist_add(self.db, "w:aa:bb:cc:00:00:01", -55, 1060.0)  # inserted
        self.db.commit()
        rows = self.db.execute("SELECT ts, v FROM rssi_hist ORDER BY ts").fetchall()
        self.assertEqual(rows, [(1000.0, -50.0), (1060.0, -55.0)])

    def test_wifi_poll_wpa_scan_results_and_update(self):
        oui = {"AABBCC": "Acme"}
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:00:00:01\t2412\t0\t-48\t[WPA2-PSK-CCMP] OfficeNet\n"
            "aa:bb:cc:00:00:02\t2484\t0\t-60\t[ESS]\n"
            "11:22:33:00:00:03\t5180\t0\t-70\t[WPA2-EAP] FiveG\n"
        )
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out), \
                mock.patch.object(rf_collector.time, "time", return_value=2000.0):
            rf_collector.wifi_poll(self.db, oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 3)
        self.assertTrue(st["wifi_5ghz_seen"])

        rows = {
            r[0]: r[1:]
            for r in self.db.execute("SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor FROM wifi")
        }
        self.assertEqual(rows["aa:bb:cc:00:00:01"], ("OfficeNet", 1, 2412, -48, "[WPA2-PSK-CCMP]", "Acme"))
        self.assertEqual(rows["aa:bb:cc:00:00:02"], ("<hidden>", 14, 2484, -60, "[ESS]", "Acme"))
        self.assertEqual(rows["11:22:33:00:00:03"], ("FiveG", 36, 5180, -70, "[WPA2-EAP]", ""))

        events = self.db.execute("SELECT kind FROM events").fetchall()
        self.assertEqual(len(events), 3)

        # Second poll updates RSSI and writes rssi_hist
        scan_out_2 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:00:00:01\t2412\t0\t-45\t[WPA2-PSK-CCMP] OfficeNet\n"
        )
        with mock.patch.object(rf_collector, "wpa", return_value=scan_out_2), \
                mock.patch.object(rf_collector.time, "time", return_value=2100.0):
            rf_collector.wifi_poll(self.db, oui, st)
        hist = self.db.execute("SELECT key, v FROM rssi_hist").fetchall()
        self.assertEqual(hist, [("w:aa:bb:cc:00:00:01", -45.0)])

    def test_wifi_poll_dumpsys_fallback_and_standby(self):
        st = {"cycles": 0}
        # Pre-seed an old rssi_hist row that should be pruned on cycles % 600 == 0
        self.db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:old", 10.0, -80.0))
        self.db.commit()

        with mock.patch.object(rf_collector, "wpa", return_value="ERR no ctrl"), \
                mock.patch.object(rf_collector, "dumpsys_bss", return_value=[("aa:bb:cc:99:88:77", 2437, -58, "FallbackNet")]):
            rf_collector.wifi_poll(self.db, {"AABBCC": "Acme"}, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        self.assertEqual(st["wifi_networks"], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

        # Standby when both wpa and dumpsys fail
        st2 = {}
        with mock.patch.object(rf_collector, "wpa", return_value="ERR timeout"), \
                mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]):
            rf_collector.wifi_poll(self.db, {}, st2)
        self.assertTrue(st2["wifi"].startswith("STANDBY_CTRL_"))

    def test_usb_poll_detects_rtl_sdr_dedups_and_checks_sdcard(self):
        dev_dir = os.path.join(self.tmpdir, "usb_dev")
        os.makedirs(dev_dir, exist_ok=True)
        vid_path = os.path.join(dev_dir, "idVendor")
        pid_path = os.path.join(dev_dir, "idProduct")
        with open(vid_path, "w", encoding="utf-8") as fh:
            fh.write("0bda\n")
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write("2838\n")

        def fake_glob(pattern):
            if "idVendor" in pattern:
                return [vid_path]
            if "mmcblk1" in pattern:
                return ["/sys/block/mmcblk1"]
            return []

        st = {}
        with mock.patch.object(rf_collector.glob, "glob", side_effect=fake_glob):
            rf_collector.usb_poll(self.db, st)
            rf_collector.usb_poll(self.db, st)  # second call should not duplicate event

        self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertEqual(st["sdcard"], "MOUNTED")
        events = self.db.execute("SELECT src, kind, data FROM events").fetchall()
        self.assertEqual(events, [("usb", "rtl_sdr_present", "0bda:2838")])

        # Absent device and no sdcard
        st2 = {}
        with mock.patch.object(rf_collector.glob, "glob", return_value=[]):
            rf_collector.usb_poll(self.db, st2)
        self.assertEqual(st2["rtl_sdr"], "STANDBY_NOT_PRESENT")
        self.assertEqual(st2["sdcard"], "STANDBY")

    def test_lte_poll_fresh_stale_missing_and_sidecar(self):
        # Missing LTE_STATE
        st_missing = {}
        rf_collector.lte_poll(self.db, st_missing)
        self.assertEqual(st_missing["lte"], "UNAVAILABLE")
        self.assertEqual(st_missing["lte_cells"], [])

        # Fresh LTE_STATE + SIDE
        now = time.time()
        with open(rf_collector.LTE_STATE, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "status": "CAPTURE_ARMED",
                    "state": "DIAG_SIB_LIVE",
                    "bytes": 1234,
                    "sim": "READY",
                    "ring_bytes": 555,
                    "diag_decode_ts": now - 60,
                    "cells": [{"pci": 42, "earfcn": 2100}],
                },
                fh,
            )
        with open(rf_collector.SIDE, "w", encoding="utf-8") as fh:
            json.dump({"sim": "READY", "mcc": 310}, fh)

        st_fresh = {}
        rf_collector.lte_poll(self.db, st_fresh)
        self.assertEqual(st_fresh["lte"], "DIAG_SIB_LIVE")
        self.assertEqual(st_fresh["lte_sim"], "READY")
        self.assertEqual(len(st_fresh["lte_cells"]), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)

        # Stale diag_decode_ts clears lte_cells
        with open(rf_collector.LTE_STATE, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "status": "CAPTURE_STANDBY_NO_SIM",
                    "diag_decode_ts": now - 3600,
                    "cells": [{"pci": 42}],
                },
                fh,
            )
        st_stale = {}
        rf_collector.lte_poll(self.db, st_stale)
        self.assertEqual(st_stale["lte"], "CAPTURE_STANDBY_NO_SIM")
        self.assertEqual(st_stale["lte_cells"], [])


if __name__ == "__main__":
    unittest.main()
