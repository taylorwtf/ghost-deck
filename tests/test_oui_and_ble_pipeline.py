#!/usr/bin/env python3
"""Unit and integration tests for offline OUI loading, Wi-Fi vendor backfill,
ble_poll.sh sidecar handoff, rf_collector BLE ingestion, rf_watchdog BLE tracker
alerts, and deck_server BLE telemetry surfacing.
"""
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server
import rf_collector
import rf_watchdog


class TestOuiAndWifiVendor(unittest.TestCase):
    def test_bundled_oui_txt_non_empty_and_resolves_vendors(self):
        oui_path = os.path.join(DECK_DIR, "oui.txt")
        self.assertTrue(os.path.isfile(oui_path))
        self.assertGreater(os.path.getsize(oui_path), 1000)
        oui = rf_collector.load_oui(oui_path)
        self.assertGreaterEqual(len(oui), 150)
        self.assertEqual(oui.get("001A11"), "Google, Inc.")
        self.assertEqual(oui.get("000393"), "Apple, Inc.")
        self.assertEqual(oui.get("B827EB"), "Raspberry Pi Foundation")
        self.assertEqual(oui.get("00156D"), "Ubiquiti Inc.")

    def test_load_oui_parses_hex_base16_and_compact_formats(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "mixed_oui.txt")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(
                    "# comment line\n"
                    "\n"
                    "00-1A-11   (hex)\t\tGoogle, Inc.\n"
                    "001B63     (base 16)\t\tApple, Inc.\n"
                    "246F28 Espressif Inc.\n"
                    "dc:a6:32 Raspberry Pi Trading Ltd\n"
                    "1600 Amphitheatre Parkway\n"
                    "NOTHEX Invalid Vendor\n"
                )
            oui = rf_collector.load_oui(p)
            self.assertEqual(oui.get("001A11"), "Google, Inc.")
            self.assertEqual(oui.get("001B63"), "Apple, Inc.")
            self.assertEqual(oui.get("246F28"), "Espressif Inc.")
            self.assertEqual(oui.get("DCA632"), "Raspberry Pi Trading Ltd")
            self.assertNotIn("1600", oui)
            self.assertNotIn("NOTHEX", oui)

    def test_wifi_poll_backfills_empty_vendor_in_both_paths(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "rf.db")
            orig_db = rf_collector.DB
            rf_collector.DB = db_path
            try:
                db = rf_collector.db_init()
                now = time.time() - 100
                # Pre-populate existing rows with blank vendor
                db.execute(
                    "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                    ("00:1a:11:aa:bb:cc", "OldNet", 6, 2437, -60, "?", "", now, now),
                )
                db.execute(
                    "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                    ("00:03:93:11:22:33", "AppleAP", 36, 5180, -55, "WPA2", "", now, now),
                )
                db.commit()

                oui = {"001A11": "Google, Inc.", "000393": "Apple, Inc."}

                # Path 1: dumpsys fallback
                st1 = {}
                with mock.patch.object(rf_collector, "wpa", return_value="ERR offline"), \
                     mock.patch.object(rf_collector, "dumpsys_bss",
                                       return_value=[("00:1a:11:aa:bb:cc", 2437, -58, "OldNet")]):
                    rf_collector.wifi_poll(db, oui, st1)
                v1 = db.execute("SELECT vendor FROM wifi WHERE bssid='00:1a:11:aa:bb:cc'").fetchone()[0]
                self.assertEqual(v1, "Google, Inc.")

                # Path 2: wpa_ctrl SCAN_RESULTS
                st2 = {}
                scan_out = "bssid / frequency / signal level / flags / ssid\n00:03:93:11:22:33\t5180\t0\t-52\t[WPA2-PSK-CCMP] AppleAP\n"
                with mock.patch.object(rf_collector, "wpa", return_value=scan_out):
                    rf_collector.wifi_poll(db, oui, st2)
                v2 = db.execute("SELECT vendor FROM wifi WHERE bssid='00:03:93:11:22:33'").fetchone()[0]
                self.assertEqual(v2, "Apple, Inc.")
                db.close()
            finally:
                rf_collector.DB = orig_db


class TestBlePollAndCollector(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root_dir = os.path.join(self.td.name, "edge-core")
        os.makedirs(self.root_dir, mode=0o700)
        os.chmod(self.root_dir, 0o700)
        self.uid = os.getuid()
        self.db_path = os.path.join(self.td.name, "rf.db")
        self.orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        self.db = rf_collector.db_init()
        self.oui = rf_collector.load_oui(os.path.join(DECK_DIR, "oui.txt"))

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self.orig_db
        self.td.cleanup()

    def test_ble_poll_sh_writes_atomic_live_and_standby_snapshots(self):
        ble_poll_sh = os.path.join(DECK_DIR, "ble_poll.sh")
        self.assertTrue(os.path.isfile(ble_poll_sh))
        sidecar = os.path.join(self.root_dir, "ble_state.json")

        # Mock trusted bridge binary emitting live scan JSON
        bridge_bin = os.path.join(self.root_dir, "mock_bridge.sh")
        with open(bridge_bin, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/bin/sh\n"
                'printf \'{"ts":%s,"status":"LIVE","adapter_enabled":true,"scan_ms":2000,"source":"android_ble_bridge","devices":[{"addr":"AA:BB:CC:DD:EE:01","name":"Beacon1","rssi":-61,"company_ids":[76],"mfr_data":{"004C":"121910050102030405060708"},"service_uuids":[],"ts":%s}]}\\n\' "$(date +%s)" "$(date +%s)"\n'
            )
        os.chmod(bridge_bin, 0o700)

        env = os.environ.copy()
        env.update({
            "BLE_SIDECAR": sidecar,
            "BLE_BRIDGE_BIN": bridge_bin,
            "BLE_TRUST_UID": str(self.uid),
        })
        res = subprocess.run(["/bin/sh", ble_poll_sh, "--once"], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(os.path.isfile(sidecar))
        self.assertEqual(os.stat(sidecar).st_mode & 0o777, 0o600)

        # Ingest with rf_collector.ble_poll
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "LIVE")
        self.assertEqual(st["ble_devices"], 1)
        row = self.db.execute(
            "SELECT addr, name, rssi, vendor, tracker_hint, seen_count FROM ble WHERE addr='AA:BB:CC:DD:EE:01'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "Beacon1")
        self.assertEqual(row[2], -61)
        self.assertEqual(row[3], "Apple, Inc.")
        self.assertEqual(row[4], "AirTag/FindMy")
        self.assertEqual(row[5], 1)

        # Untrusted world-writable bridge_bin must be refused and produce STANDBY_STACK_LOCKED
        os.chmod(bridge_bin, 0o777)
        res2 = subprocess.run(["/bin/sh", ble_poll_sh, "--once"], env=env, capture_output=True, text=True)
        self.assertEqual(res2.returncode, 0)
        st2 = {}
        rf_collector.ble_poll(self.db, self.oui, st2, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st2["ble"], "STANDBY_STACK_LOCKED")
        self.assertEqual(st2.get("ble_devices", 0), 0)

    def test_ble_poll_rejects_untrusted_stale_and_disabled_sidecars(self):
        sidecar = os.path.join(self.root_dir, "ble_state.json")
        now = time.time()

        # 1. Missing sidecar -> STANDBY
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # 2. Stale sidecar -> STANDBY
        with open(sidecar, "w", encoding="utf-8") as fh:
            json.dump({"ts": now - 120, "status": "LIVE", "adapter_enabled": True, "devices": []}, fh)
        os.chmod(sidecar, 0o600)
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # 3. Adapter disabled -> STANDBY
        with open(sidecar, "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "status": "LIVE", "adapter_enabled": False, "devices": []}, fh)
        os.chmod(sidecar, 0o600)
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # 4. World-writable sidecar -> STANDBY
        with open(sidecar, "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "status": "LIVE", "adapter_enabled": True, "devices": []}, fh)
        os.chmod(sidecar, 0o666)
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")
        os.chmod(sidecar, 0o600)

        # 5. Symlink sidecar -> STANDBY
        sym = os.path.join(self.root_dir, "sym_ble.json")
        os.symlink(sidecar, sym)
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sym, ttl_s=60, expected_uid=self.uid)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")

        # 6. Wrong UID -> STANDBY
        st = {}
        rf_collector.ble_poll(self.db, self.oui, st, sidecar=sidecar, ttl_s=60, expected_uid=self.uid + 999)
        self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")


class TestWatchdogBleTrackerAndServer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.td.name, "rf.db")
        self.orig_collector_db = rf_collector.DB
        rf_collector.DB = self.db_path
        self.db = rf_collector.db_init()
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self.orig_collector_db
        self.td.cleanup()

    def test_watchdog_emits_tracker_alert_when_live_and_silent_in_standby(self):
        now = time.time()
        # Persistent AirTag (dwell 420s, 5 hits) + Tile (dwell 360s, 4 hits) + transient SmartTag (dwell 30s, 1 hit)
        self.db.execute(
            "INSERT INTO ble VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("AA:11:22:33:44:55", "", -58, "Apple, Inc.", "004C",
             json.dumps({"004C": "12191005aabbccdd"}), "", "AirTag/FindMy",
             now - 420, now - 5, 5),
        )
        self.db.execute(
            "INSERT INTO ble VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("BB:11:22:33:44:55", "Tile Mate", -67, "Tile, Inc.", "067C",
             "{}", "0000feed-0000-1000-8000-00805f9b34fb", "",
             now - 360, now - 10, 4),
        )
        self.db.execute(
            "INSERT INTO ble VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("CC:11:22:33:44:55", "SmartTag", -74, "Samsung Electronics Co., Ltd.", "0075",
             "{}", "0000fd5a-0000-1000-8000-00805f9b34fb", "",
             now - 30, now - 5, 1),
        )
        self.db.commit()

        # Standby: must stay completely silent
        alerts_sb = []
        base_sb = {}
        active_sb = rf_watchdog.evaluate_ble_trackers(
            self.db, {"ble": "STANDBY_STACK_LOCKED"}, base_sb, alerts_sb, ts=now
        )
        self.assertFalse(active_sb)
        self.assertEqual(alerts_sb, [])

        # Live: must alert on persistent AirTag and Tile, not transient SmartTag
        alerts_live = []
        base_live = {}
        active_live = rf_watchdog.evaluate_ble_trackers(
            self.db, {"ble": "LIVE"}, base_live, alerts_live, ts=now
        )
        self.assertTrue(active_live)
        self.assertEqual(len(alerts_live), 2)
        keys = {a["key"] for a in alerts_live}
        self.assertEqual(keys, {"BLE_TRACKER:AA:11:22:33:44:55", "BLE_TRACKER:BB:11:22:33:44:55"})
        for a in alerts_live:
            self.assertEqual(a["sev"], "HIGH")
            self.assertEqual(a["rule"], "BLE_TRACKER")

    def test_deck_server_surfaces_ble_status_devices_and_alerts(self):
        now = time.time()
        self.db.execute(
            "INSERT INTO ble VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("AA:11:22:33:44:55", "Tag01", -59, "Apple, Inc.", "004C",
             json.dumps({"004C": "12191005aabbccdd"}), "", "AirTag/FindMy",
             now - 420, now - 2, 5),
        )
        self.db.commit()

        sent_dir = os.path.join(self.td.name, "edge-core")
        os.makedirs(sent_dir, exist_ok=True)
        with open(os.path.join(sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "wifi": "LIVE", "ble": "LIVE", "ble_devices": 1, "ble_ts": now}, fh)
        with open(os.path.join(sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "ts": time.strftime("%FT%T%z"),
                "watch": "LIVE",
                "rules_active": ["NEW_BSSID", "BLE:TRACKER_ACTIVE"],
                "alerts": [{"ts": time.strftime("%FT%T%z"), "sev": "HIGH", "rule": "BLE_TRACKER", "key": "BLE_TRACKER:AA:11:22:33:44:55", "data": "AirTag/FindMy AA:11:22:33:44:55"}],
            }, fh)

        orig_rfdb = deck_server.RFDB
        orig_sent = deck_server.SENT
        orig_tok = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.SENT = sent_dir
        deck_server.AUTH_TOKEN = "test-ble-token-123"
        srv = deck_server.ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            hdrs = {"Authorization": "Bearer test-ble-token-123", "Host": f"127.0.0.1:{port}"}
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/stage2", headers=hdrs)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            bundle = json.loads(resp.read().decode())
            self.assertEqual(bundle["state"]["ble"], "LIVE")
            self.assertEqual(bundle["ble_n"], 1)
            self.assertEqual(bundle["ble_tracker_alerts"], 1)
            self.assertEqual(len(bundle["ble"]), 1)
            self.assertEqual(bundle["ble"][0]["tracker_hint"], "AirTag/FindMy")

            conn.request("GET", "/api/ble", headers=hdrs)
            resp2 = conn.getresponse()
            self.assertEqual(resp2.status, 200)
            ble_list = json.loads(resp2.read().decode())
            self.assertEqual(len(ble_list), 1)
            self.assertEqual(ble_list[0]["addr"], "AA:11:22:33:44:55")

            conn.request("GET", "/api/export/ble", headers=hdrs)
            resp3 = conn.getresponse()
            self.assertEqual(resp3.status, 200)
            csv_txt = resp3.read().decode()
            self.assertIn("AA:11:22:33:44:55", csv_txt)
            self.assertIn("AirTag/FindMy", csv_txt)
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            deck_server.RFDB = orig_rfdb
            deck_server.SENT = orig_sent
            deck_server.AUTH_TOKEN = orig_tok


if __name__ == "__main__":
    unittest.main()
