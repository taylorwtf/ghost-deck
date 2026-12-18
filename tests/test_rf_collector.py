import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rf_collector = _load_module("rf_collector", os.path.join(DECK_DIR, "rf_collector.py"))
deck_server = _load_module("deck_server", os.path.join(DECK_DIR, "deck_server.py"))


class TestLoadOui(unittest.TestCase):
    def test_bundled_oui_non_empty_and_resolves_common_vendors(self):
        oui_path = os.path.join(DECK_DIR, "oui.txt")
        self.assertGreater(os.path.getsize(oui_path), 0)
        table = rf_collector.load_oui()
        self.assertGreaterEqual(len(table), 100)
        self.assertIn("Apple", table.get("000393", ""))
        self.assertIn("Ubiquiti", table.get("24A43C", ""))
        self.assertIn("Cisco", table.get("00000C", ""))
        self.assertIn("TP-LINK", table.get("50C7BF", "").upper())
        self.assertIn("NETGEAR", table.get("00095B", "").upper())
        self.assertIn("Espressif", table.get("240AC4", ""))
        self.assertIn("Raspberry Pi", table.get("B827EB", ""))
        self.assertIn("Samsung", table.get("0007AB", ""))

    def test_load_oui_parses_ieee_and_compact_multiword_formats(self):
        sample = "\n".join([
            "# Comment line",
            "",
            "AA-BB-CC   (hex)\t\tCisco Systems, Inc",
            "11-22-33 (hex)   Aruba, a Hewlett Packard Enterprise Company",
            "445566 (base 16)\tTP-Link Corporation Limited",
            "AABBDD Apple Inc. Wireless",
            "CC-DD-EE Ubiquiti Networks Inc",
            "77:88:99   Google Nest Labs",
            "DEADBEEF Not Six Hex Chars",
            "   1234 Street Address Line",
            "001122 SingleWord",
        ])
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write(sample)
            tmp_path = f.name
        try:
            table = rf_collector.load_oui(tmp_path)
            self.assertEqual(table["AABBCC"], "Cisco Systems, Inc")
            self.assertEqual(table["112233"], "Aruba, a Hewlett Packard Enterprise Company")
            self.assertEqual(table["445566"], "TP-Link Corporation Limited")
            self.assertEqual(table["AABBDD"], "Apple Inc. Wireless")
            self.assertEqual(table["CCDDEE"], "Ubiquiti Networks Inc")
            self.assertEqual(table["778899"], "Google Nest Labs")
            self.assertEqual(table["001122"], "SingleWord")
            self.assertNotIn("DEADBE", table)
        finally:
            os.unlink(tmp_path)


class TestWifiPollVendorEnrichment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "rf.db")
        self.orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()
        self.oui = rf_collector.load_oui()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self.orig_db
        self.tmp.cleanup()

    def test_wpa_supplicant_populates_and_backfills_blank_vendor(self):
        # Pre-seed an existing row with a blank vendor (as left behind by 0-byte oui.txt)
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("24:a4:3c:11:22:33", "OldSSID", 6, 2437, -70, "WPA2", "", 100.0, 100.0),
        )
        self.db.commit()

        scan_output = "\n".join([
            "bssid / frequency / signal level / flags / ssid",
            "24:a4:3c:11:22:33\t2437\t0\t-55\t[WPA2-PSK-CCMP][ESS] OfficeAP",
            "b8:27:eb:aa:bb:cc\t5180\t0\t-62\t[WPA2-PSK-CCMP][ESS] PiHotspot",
        ])
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_output):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 2)

        row_existing = self.db.execute(
            "SELECT ssid, vendor FROM wifi WHERE bssid=?", ("24:a4:3c:11:22:33",)
        ).fetchone()
        self.assertEqual(row_existing[0], "OfficeAP")
        self.assertIn("Ubiquiti", row_existing[1])

        row_new = self.db.execute(
            "SELECT ssid, vendor FROM wifi WHERE bssid=?", ("b8:27:eb:aa:bb:cc",)
        ).fetchone()
        self.assertEqual(row_new[0], "PiHotspot")
        self.assertIn("Raspberry Pi", row_new[1])

    def test_dumpsys_populates_and_backfills_blank_vendor(self):
        # Pre-seed an existing row with a blank vendor
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("50:c7:bf:01:02:03", "HomeOld", 1, 2412, -75, "?", "", 100.0, 100.0),
        )
        self.db.commit()

        dumpsys_rows = [
            ("50:c7:bf:01:02:03", 2412, -58, "HomeWiFi"),
            ("00:03:93:de:ad:be", 5220, -64, "AppleNet"),
        ]
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value="ERR unreachable"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_rows):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")
        self.assertEqual(st["wifi_networks"], 2)

        row_existing = self.db.execute(
            "SELECT ssid, vendor FROM wifi WHERE bssid=?", ("50:c7:bf:01:02:03",)
        ).fetchone()
        self.assertEqual(row_existing[0], "HomeWiFi")
        self.assertIn("TP-LINK", row_existing[1].upper())

        row_new = self.db.execute(
            "SELECT ssid, vendor FROM wifi WHERE bssid=?", ("00:03:93:de:ad:be",)
        ).fetchone()
        self.assertEqual(row_new[0], "AppleNet")
        self.assertIn("Apple", row_new[1])


class TestBlePollSidecar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_ble_side = rf_collector.BLE_SIDE
        self.orig_side = rf_collector.SIDE
        rf_collector.BLE_SIDE = os.path.join(self.tmp.name, "ble_state.json")
        rf_collector.SIDE = os.path.join(self.tmp.name, "rf_state.json")

    def tearDown(self):
        rf_collector.BLE_SIDE = self.orig_ble_side
        rf_collector.SIDE = self.orig_side
        self.tmp.cleanup()

    def test_missing_sidecars_standby(self):
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")
        self.assertNotIn("ble_devices", st)

    def test_fresh_valid_dedicated_ble_sidecar_live(self):
        payload = {
            "ts": 990.0,
            "status": "LIVE",
            "devices": [
                {"addr": "AA:BB:CC:11:22:33", "rssi": -61, "name": "Beacon1"},
                {"addr": "DD:EE:FF:44:55:66", "rssi": -72},
            ],
        }
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "LIVE")
        self.assertEqual(st["ble_devices"], 2)
        self.assertEqual(st["ble_ts"], 990.0)
        self.assertEqual(st["ble_src"], "ble_state.json")

    def test_fresh_valid_rf_state_nested_ble_live(self):
        payload = {
            "ts": 995.0,
            "sim": "ABSENT",
            "ble": {
                "devices": [{"addr": "11:22:33:44:55:66", "rssi": -55}],
            },
        }
        with open(rf_collector.SIDE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "LIVE")
        self.assertEqual(st["ble_devices"], 1)
        self.assertEqual(st["ble_src"], "rf_state.json")

    def test_fresh_zero_devices_valid_live(self):
        payload = {"ts": 998.0, "devices": []}
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "LIVE")
        self.assertEqual(st["ble_devices"], 0)

    def test_stale_sidecar_reverts_to_standby(self):
        payload = {"ts": 800.0, "devices": [{"addr": "AA:BB:CC:DD:EE:FF"}]}
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        st = {"ble": "LIVE", "ble_devices": 5}
        rf_collector.ble_poll(None, st, now=1000.0, max_age=120)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")
        self.assertNotIn("ble_devices", st)

    def test_malformed_json_standby(self):
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

    def test_non_ble_rf_state_json_stays_standby(self):
        with open(rf_collector.SIDE, "w", encoding="utf-8") as f:
            json.dump({"ts": 999.0, "sim": "READY", "cells": []}, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

    def test_invalid_schema_and_standby_status_rejected(self):
        # devices is not a list of dicts
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump({"ts": 999.0, "devices": ["bad"]}, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # explicit STANDBY status must not report LIVE
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump({"ts": 999.0, "status": "STANDBY_STACK_LOCKED", "devices": []}, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # boolean timestamp rejected
        with open(rf_collector.BLE_SIDE, "w", encoding="utf-8") as f:
            json.dump({"ts": True, "devices": []}, f)
        st = {}
        rf_collector.ble_poll(None, st, now=1000.0)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")


class TestEstateOptionalBleDaemon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_ble_script = deck_server.BLE_POLL_SCRIPT

    def tearDown(self):
        deck_server.BLE_POLL_SCRIPT = self.orig_ble_script
        self.tmp.cleanup()

    def test_unprovisioned_ble_poll_not_counted_as_failed_core_daemon(self):
        deck_server.BLE_POLL_SCRIPT = os.path.join(self.tmp.name, "missing_ble_poll.sh")
        fake_procs = {
            "100": b"python3\x00/root/deck/deck_server.py",
            "101": b"python3\x00/root/deck/rf_collector.py",
            "102": b"python3\x00/root/deck/lte/lte_watch.py",
            "103": b"python3\x00/root/deck/lte_decode.py",
            "104": b"python3\x00/root/deck/usb_pull.py",
            "105": b"python3\x00/root/deck/gnss_log.py",
            "106": b"python3\x00/root/deck/talk_ptt.py",
            "107": b"/bin/sh\x00/root/deck/deck_watchdog.sh",
        }

        real_open = open

        def fake_open(path, mode="r", *args, **kwargs):
            if isinstance(path, str) and path.startswith("/proc/") and path.endswith("/cmdline"):
                pid = path.split("/")[2]
                if pid in fake_procs:
                    return mock.mock_open(read_data=fake_procs[pid])()
                raise FileNotFoundError(path)
            return real_open(path, mode, *args, **kwargs)

        with mock.patch("os.listdir", return_value=list(fake_procs.keys())), \
             mock.patch("builtins.open", side_effect=fake_open):
            res = deck_server.estate()

        self.assertEqual(res["daemons_total"], 8)
        self.assertEqual(res["daemons_up"], 8)
        self.assertNotIn("ble_poll", res["daemons"])
        self.assertEqual(res["optional_daemons"]["ble_poll"], "not_provisioned")

    def test_provisioned_ble_poll_included_in_daemon_health(self):
        ble_path = os.path.join(self.tmp.name, "ble_poll.sh")
        with open(ble_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        deck_server.BLE_POLL_SCRIPT = ble_path

        with mock.patch("os.listdir", return_value=[]):
            res = deck_server.estate()

        self.assertEqual(res["daemons_total"], 9)
        self.assertIn("ble_poll", res["daemons"])
        self.assertEqual(res["daemons"]["ble_poll"], 0)
        self.assertEqual(res["optional_daemons"]["ble_poll"], "stopped")


if __name__ == "__main__":
    unittest.main()
