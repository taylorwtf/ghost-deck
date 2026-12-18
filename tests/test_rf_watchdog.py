#!/usr/bin/env python3
"""Unit and integration tests for Wi-Fi alert rules and cipher normalization in deck/rf_watchdog.py."""

import os
import sqlite3
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


def _make_memory_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    return conn


class TestCipherNormalization(unittest.TestCase):
    def test_open_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("[ESS]"), "OPEN")
        self.assertEqual(rf_watchdog.normalize_cipher("[ESS][WPS]"), "OPEN")
        self.assertEqual(rf_watchdog.normalize_cipher("[IBSS]"), "OPEN")
        self.assertEqual(rf_watchdog.normalize_cipher("OPEN"), "OPEN")

    def test_wep_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("[WEP][ESS]"), "WEP")
        self.assertEqual(rf_watchdog.normalize_cipher("[WEP-40][ESS]"), "WEP")
        self.assertEqual(rf_watchdog.normalize_cipher("WEP"), "WEP")

    def test_legacy_wpa_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA-PSK-TKIP][ESS]"), "WPA")
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA-PSK-CCMP+TKIP][ESS]"), "WPA")
        self.assertEqual(rf_watchdog.normalize_cipher("WPA-PSK"), "WPA")

    def test_wpa2_and_rsn_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA2-PSK-CCMP][ESS]"), "WPA2")
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA-PSK-TKIP][WPA2-PSK-CCMP][ESS]"), "WPA2")
        self.assertEqual(rf_watchdog.normalize_cipher("[RSN-PSK-CCMP][ESS]"), "WPA2")
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA2-EAP-CCMP][ESS]"), "WPA2")

    def test_wpa3_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA2-PSK+SAE-CCMP][ESS]"), "WPA3")
        self.assertEqual(rf_watchdog.normalize_cipher("[WPA3-SAE-CCMP][ESS]"), "WPA3")
        self.assertEqual(rf_watchdog.normalize_cipher("[RSN-SAE-CCMP][ESS]"), "WPA3")
        self.assertEqual(rf_watchdog.normalize_cipher("[RSN-OWE-CCMP][ESS]"), "WPA3")

    def test_unknown_and_missing_flags(self):
        self.assertEqual(rf_watchdog.normalize_cipher("?"), "UNKNOWN")
        self.assertEqual(rf_watchdog.normalize_cipher(""), "UNKNOWN")
        self.assertEqual(rf_watchdog.normalize_cipher(None), "UNKNOWN")
        self.assertEqual(rf_watchdog.normalize_cipher("UNKNOWN"), "UNKNOWN")


class TestOpenCipherRule(unittest.TestCase):
    def setUp(self):
        rf_watchdog.ALERT_T.clear()
        self.db = _make_memory_db()

    def tearDown(self):
        self.db.close()

    def test_ess_open_emits_alert_and_sqlite_event(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        rows = [("aa:bb:cc:dd:ee:01", "CafeGuest", 2412, -55, "[ESS]", ts)]

        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, ts)

        oc_alerts = [a for a in alerts if a["rule"] == "OPEN_CIPHER"]
        self.assertEqual(len(oc_alerts), 1)
        self.assertEqual(oc_alerts[0]["sev"], "INFO")
        self.assertEqual(oc_alerts[0]["key"], "OPEN_CIPHER:aa:bb:cc:dd:ee:01")
        self.assertIn("CafeGuest", oc_alerts[0]["data"])
        self.assertIn("OPEN", oc_alerts[0]["data"])
        for field in ("ts", "sev", "rule", "key", "data"):
            self.assertIn(field, oc_alerts[0])

        evts = self.db.execute(
            "SELECT src, kind, data FROM events WHERE kind='OPEN_CIPHER'"
        ).fetchall()
        self.assertEqual(len(evts), 1)
        self.assertEqual(evts[0][0], "watchdog")
        self.assertEqual(evts[0][1], "OPEN_CIPHER")
        self.assertIn("CafeGuest", evts[0][2])

    def test_legacy_wpa_and_wep_emit_open_cipher(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        rows = [
            ("aa:bb:cc:dd:ee:02", "LegacyWPA", 2437, -60, "[WPA-PSK-TKIP][ESS]", ts),
            ("aa:bb:cc:dd:ee:03", "OldWEP", 2462, -62, "[WEP][ESS]", ts),
        ]

        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, ts)

        oc_alerts = [a for a in alerts if a["rule"] == "OPEN_CIPHER"]
        self.assertEqual(len(oc_alerts), 2)
        evts = self.db.execute(
            "SELECT kind, data FROM events WHERE kind='OPEN_CIPHER'"
        ).fetchall()
        self.assertEqual(len(evts), 2)

    def test_wpa2_wpa3_unknown_and_hidden_do_not_trigger_open_cipher(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        rows = [
            ("aa:bb:cc:dd:ee:10", "SecureWPA2", 2412, -50, "[WPA2-PSK-CCMP][ESS]", ts),
            ("aa:bb:cc:dd:ee:11", "SecureWPA3", 5180, -52, "[WPA3-SAE-CCMP][ESS]", ts),
            ("aa:bb:cc:dd:ee:12", "DumpsysFallback", 2437, -58, "?", ts),
            ("aa:bb:cc:dd:ee:13", "<hidden>", 2462, -65, "[ESS]", ts),
            ("aa:bb:cc:dd:ee:14", "", 2462, -65, "[ESS]", ts),
        ]

        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, ts)

        oc_alerts = [a for a in alerts if a["rule"] == "OPEN_CIPHER"]
        self.assertEqual(oc_alerts, [])
        evts = self.db.execute(
            "SELECT * FROM events WHERE kind='OPEN_CIPHER'"
        ).fetchall()
        self.assertEqual(evts, [])

    def test_open_cipher_deduplicated_per_bssid_and_day(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        day1 = 1_700_000_000.0
        rows = [("aa:bb:cc:dd:ee:20", "OpenNet", 2412, -55, "[ESS]", day1)]

        # Same day, two cycles -> only 1 alert and 1 event
        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, day1)
        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, day1 + 60)

        self.assertEqual(len([a for a in alerts if a["rule"] == "OPEN_CIPHER"]), 1)
        self.assertEqual(
            len(self.db.execute("SELECT * FROM events WHERE kind='OPEN_CIPHER'").fetchall()),
            1,
        )

        # Next day -> emits again
        day2 = day1 + 86400.0
        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, day2)
        self.assertEqual(len([a for a in alerts if a["rule"] == "OPEN_CIPHER"]), 2)
        self.assertEqual(
            len(self.db.execute("SELECT * FROM events WHERE kind='OPEN_CIPHER'").fetchall()),
            2,
        )


class TestEvilTwinRule(unittest.TestCase):
    def setUp(self):
        rf_watchdog.ALERT_T.clear()
        self.db = _make_memory_db()

    def tearDown(self):
        self.db.close()

    def test_baselined_mesh_channels_1_and_6_stay_quiet(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        mesh_rows = [
            ("11:22:33:44:55:01", "OfficeMesh", 2412, -52, "[WPA2-PSK-CCMP][ESS]", ts),
            ("11:22:33:44:55:02", "OfficeMesh", 2437, -56, "[WPA2-PSK-CCMP][ESS]", ts),
        ]

        # Cycle 1: establish baseline
        rf_watchdog.process_wifi_rows(mesh_rows, base, alerts, self.db, ts)
        # Cycle 2 & 3: steady-state monitoring
        rf_watchdog.process_wifi_rows(mesh_rows, base, alerts, self.db, ts + 10)
        rf_watchdog.process_wifi_rows(mesh_rows, base, alerts, self.db, ts + 20)

        et_alerts = [a for a in alerts if a["rule"] == "EVIL_TWIN"]
        self.assertEqual(et_alerts, [])
        et_evts = self.db.execute("SELECT * FROM events WHERE kind='EVIL_TWIN'").fetchall()
        self.assertEqual(et_evts, [])

    def test_cross_band_rogue_cloning_5ghz_ssid_triggers_evil_twin(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        baseline_rows = [
            ("11:22:33:44:55:10", "Corp5G", 5180, -48, "[WPA2-PSK-CCMP][ESS]", ts),
        ]
        # Cycle 1: establish 5 GHz baseline
        rf_watchdog.process_wifi_rows(baseline_rows, base, alerts, self.db, ts)
        self.assertEqual([a for a in alerts if a["rule"] == "EVIL_TWIN"], [])

        # Cycle 2: 2.4 GHz rogue appears cloning Corp5G
        rogue_rows = baseline_rows + [
            ("de:ad:be:ef:00:01", "Corp5G", 2437, -40, "[WPA2-PSK-CCMP][ESS]", ts + 10),
        ]
        rf_watchdog.process_wifi_rows(rogue_rows, base, alerts, self.db, ts + 10)

        et_alerts = [a for a in alerts if a["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(et_alerts), 1)
        self.assertEqual(et_alerts[0]["sev"], "HIGH")
        self.assertEqual(et_alerts[0]["key"], "EVIL_TWIN:Corp5G:de:ad:be:ef:00:01")
        self.assertIn("2437", et_alerts[0]["data"])
        self.assertIn("5180", et_alerts[0]["data"])

        et_evts = self.db.execute(
            "SELECT src, kind, data FROM events WHERE kind='EVIL_TWIN'"
        ).fetchall()
        self.assertEqual(len(et_evts), 1)
        self.assertEqual(et_evts[0][0], "watchdog")
        self.assertEqual(et_evts[0][1], "EVIL_TWIN")
        self.assertEqual(et_evts[0][2], et_alerts[0]["data"])

    def test_cipher_downgrade_on_baselined_ssid_triggers_evil_twin(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        baseline_rows = [
            ("11:22:33:44:55:20", "HomeWiFi", 2412, -50, "[WPA2-PSK-CCMP][ESS]", ts),
            ("11:22:33:44:55:21", "HomeWiFi", 2437, -54, "[WPA2-PSK-CCMP][ESS]", ts),
        ]
        # Cycle 1: baseline both APs as WPA2
        rf_watchdog.process_wifi_rows(baseline_rows, base, alerts, self.db, ts)

        # Cycle 2: second AP downgrades to OPEN (e.g., MAC-spoofed rogue)
        downgraded_rows = [
            ("11:22:33:44:55:20", "HomeWiFi", 2412, -50, "[WPA2-PSK-CCMP][ESS]", ts + 10),
            ("11:22:33:44:55:21", "HomeWiFi", 2437, -45, "[ESS]", ts + 10),
        ]
        rf_watchdog.process_wifi_rows(downgraded_rows, base, alerts, self.db, ts + 10)

        et_alerts = [a for a in alerts if a["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(et_alerts), 1)
        self.assertEqual(et_alerts[0]["sev"], "HIGH")
        self.assertIn("downgrade", et_alerts[0]["data"])

        et_evts = self.db.execute("SELECT * FROM events WHERE kind='EVIL_TWIN'").fetchall()
        self.assertEqual(len(et_evts), 1)

    def test_unknown_cipher_fallback_does_not_trigger_false_downgrade(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0
        rf_watchdog.process_wifi_rows(
            [("11:22:33:44:55:30", "CorpNet", 5180, -50, "[WPA2-PSK-CCMP][ESS]", ts)],
            base, alerts, self.db, ts,
        )
        # Fallback '?' on the same baselined BSSID must not trigger EVIL_TWIN
        rf_watchdog.process_wifi_rows(
            [("11:22:33:44:55:30", "CorpNet", 5180, -50, "?", ts + 10)],
            base, alerts, self.db, ts + 10,
        )
        self.assertEqual([a for a in alerts if a["rule"] == "EVIL_TWIN"], [])

    def test_legacy_list_format_watchdog_json_migration(self):
        # Legacy watchdog.json stored ssid_bss as [[bssid, mhz], ...]
        base = {
            "bssids": {"11:22:33:44:55:40": {"ssid": "LegacyNet", "first": 1000}},
            "ssid_bss": {"LegacyNet": [["11:22:33:44:55:40", 5180], ["11:22:33:44:55:40", 5180]]},
        }
        alerts = []
        ts = 1_700_000_000.0
        rows = [
            ("11:22:33:44:55:40", "LegacyNet", 5180, -50, "[WPA2-PSK-CCMP][ESS]", ts),
            ("de:ad:be:ef:00:40", "LegacyNet", 2412, -45, "[WPA2-PSK-CCMP][ESS]", ts),
        ]
        rf_watchdog.process_wifi_rows(rows, base, alerts, self.db, ts)

        et_alerts = [a for a in alerts if a["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(et_alerts), 1)
        self.assertEqual(et_alerts[0]["key"], "EVIL_TWIN:LegacyNet:de:ad:be:ef:00:40")
        self.assertIsInstance(base["ssid_bss"]["LegacyNet"], dict)
        self.assertEqual(base["ssid_bss"]["LegacyNet"]["11:22:33:44:55:40"]["cipher"], "WPA2")


class TestNewBssidPerCycleCap(unittest.TestCase):
    def setUp(self):
        rf_watchdog.ALERT_T.clear()
        self.db = _make_memory_db()

    def tearDown(self):
        self.db.close()

    def test_new_bssid_capped_per_cycle_not_across_ring_buffer(self):
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        ts = 1_700_000_000.0

        # Cycle 1: 12 new BSSIDs -> 10 NEW_BSSID alerts, 12 SQLite events
        cycle1_rows = [
            (f"aa:00:00:00:00:{i:02x}", f"Net{i}", 2412, -60, "[WPA2-PSK-CCMP][ESS]", ts)
            for i in range(12)
        ]
        rf_watchdog.process_wifi_rows(cycle1_rows, base, alerts, self.db, ts)

        nb_alerts_c1 = [a for a in alerts if a["rule"] == "NEW_BSSID"]
        self.assertEqual(len(nb_alerts_c1), 10)
        nb_evts_c1 = self.db.execute("SELECT * FROM events WHERE kind='NEW_BSSID'").fetchall()
        self.assertEqual(len(nb_evts_c1), 12)

        # Cycle 2: 10 NEW_BSSID alerts already exist in the ring; a new BSSID must still alert
        cycle2_rows = cycle1_rows + [
            ("aa:00:00:00:01:01", "NextCycleNet", 5180, -55, "[WPA2-PSK-CCMP][ESS]", ts + 10),
        ]
        rf_watchdog.process_wifi_rows(cycle2_rows, base, alerts, self.db, ts + 10)

        nb_alerts_c2 = [a for a in alerts if a["rule"] == "NEW_BSSID"]
        self.assertEqual(len(nb_alerts_c2), 11)
        self.assertIn("aa:00:00:00:01:01", nb_alerts_c2[-1]["data"])
        nb_evts_c2 = self.db.execute("SELECT * FROM events WHERE kind='NEW_BSSID'").fetchall()
        self.assertEqual(len(nb_evts_c2), 13)


if __name__ == "__main__":
    unittest.main()
