#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py deduplication, migration, watchlist fix, and dirty-gated writes."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_watchdog_db(db_path):
    with mock.patch.object(rf_collector, "DB", db_path):
        conn = rf_collector.db_init()
    conn.close()


def _init_legacy_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


def _init_multinode_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL, "
        "node_id TEXT NOT NULL DEFAULT 'tb-x704v', PRIMARY KEY(node_id, bssid))"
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
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "wake_ha_worker": rf_watchdog.wake_ha_worker,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog.wake_ha_worker = lambda *args, **kwargs: False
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
            "INSERT OR REPLACE INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_run_cycle_appends_alerts_jsonl_with_fleet_fields(self):
        alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "LedgerNet", 1, 2412, -50, "WPA2", "Vendor", 1.0, 1.0),
        ])
        with mock.patch.object(rf_watchdog, "ALERTS_JSONL", alerts_path, create=True):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            self.assertTrue(wrote)
            with open(alerts_path, "r", encoding="utf-8") as f:
                records = [json.loads(line) for line in f if line.strip()]
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["source"], "rf_watchdog")
            self.assertEqual(record["rule"], "NEW_BSSID")
            self.assertEqual(record["level"], "INFO")
            self.assertIn("LedgerNet", record["text"])
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            with open(alerts_path, "r", encoding="utf-8") as f:
                self.assertEqual(len([line for line in f if line.strip()]), 1)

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

    def _fetch_events(self, kind=None):
        conn = sqlite3.connect(self.db_path)
        try:
            if kind is None:
                return conn.execute("SELECT ts, src, kind, data FROM events").fetchall()
            return conn.execute(
                "SELECT ts, src, kind, data FROM events WHERE kind = ?", (kind,)
            ).fetchall()
        finally:
            conn.close()

    def _fetch_outbox(self):
        conn = sqlite3.connect(self.db_path)
        try:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ha_outbox'"
            ).fetchone()
            if not has_tbl:
                return []
            rows = conn.execute(
                "SELECT id, entity, state, attrs, created_ts, attempts, next_attempt_ts "
                "FROM ha_outbox ORDER BY id ASC"
            ).fetchall()
            return [
                (rid, entity, state, json.loads(attrs), created_ts, attempts, next_ts)
                for rid, entity, state, attrs, created_ts, attempts, next_ts in rows
            ]
        finally:
            conn.close()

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

        expected_key = "EVIL_TWIN:CafeWiFi:aa:00:00:00:00:01:aa:00:00:00:00:02"
        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(evil_alerts[0]["sev"], "HIGH")
        self.assertEqual(evil_alerts[0]["key"], expected_key)
        self.assertIn("aa:00:00:00:00:02@2437 vs aa:00:00:00:00:01@2412", evil_alerts[0]["data"])
        self.assertNotIn("<hidden>", base["ssid_bss"])

        # Emitted EVIL_TWIN alert must be persisted to SQLite events.
        evil_events = self._fetch_events("EVIL_TWIN")
        self.assertEqual(len(evil_events), 1)
        self.assertEqual(evil_events[0][1], "watchdog")
        self.assertEqual(evil_events[0][2], "EVIL_TWIN")
        self.assertEqual(evil_events[0][3], evil_alerts[0]["data"])

        # Cycle 2 evaluates the reversed BSSID pair (01 vs 02) and must not emit a duplicate.
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
        evil_alerts_c2 = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts_c2), 1)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)

        # Even if alerts list is cleared within the cooldown window, fresh() must suppress the reversed pair.
        base, alerts_after_clear, _ = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertEqual([a for a in alerts_after_clear if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)

    def test_unknown_ssid_skipped_for_evil_twin_and_cipher_events(self):
        now_ts = time.time()
        self._insert_wifi([
            ("00:00:00:00:00:00", "<unknown ssid>", -482, 0, -127, "?", "", now_ts, now_ts),
            ("02:00:00:00:00:00", "<unknown ssid>", -482, 0, -127, "?", "", now_ts, now_ts),
            ("dd:00:00:00:00:01", '"<unknown ssid>"', 1, 2412, -60, "?", "", now_ts, now_ts),
            ("dd:00:00:00:00:02", '"<unknown ssid>"', 6, 2437, -60, "OPEN", "", now_ts, now_ts),
            ("dd:00:00:00:00:03", "<UNKNOWN SSID>", 1, 2412, -60, "?", "", now_ts, now_ts),
            ("dd:00:00:00:00:04", "<UNKNOWN SSID>", 1, 2412, -60, "?", "", now_ts, now_ts),
        ])

        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])
        self.assertEqual(self._fetch_events("CIPHER_?"), [])
        self.assertEqual(self._fetch_events("CIPHER_OPEN"), [])
        self.assertEqual(base["ssid_bss"], {})

    def test_evil_twin_suppresses_stale_and_missing_wifi_rows(self):
        now_ts = time.time()
        stale_ts = now_ts - (7 * 86400)
        self._insert_wifi([
            # Both APs stale (7 days old)
            ("aa:11:00:00:00:01", "StaleBoth", 1, 2412, -50, "WPA2", "V", stale_ts, stale_ts),
            ("aa:11:00:00:00:02", "StaleBoth", 6, 2437, -50, "WPA2", "V", stale_ts, stale_ts),
            # One AP stale, one AP fresh
            ("aa:22:00:00:00:01", "StaleOne", 1, 2412, -50, "WPA2", "V", stale_ts, stale_ts),
            ("aa:22:00:00:00:02", "StaleOne", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
            # Fresh AP with null-last peer in wifi table
            ("aa:33:00:00:00:01", "NullLast", 1, 2412, -50, "WPA2", "V", now_ts, None),
            ("aa:33:00:00:00:02", "NullLast", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
            # Fresh AP whose peer exists only in baseline ssid_bss (not in wifi table)
            ("aa:44:00:00:00:02", "BaselineOnlyPeer", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
        ])

        base = {
            "bssids": {},
            "ssid_bss": {
                "BaselineOnlyPeer": {"aa:44:00:00:00:01": 2412},
            },
        }
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])
        # Baseline ssid_bss tracking must still record seen BSSIDs regardless of recency.
        self.assertEqual(
            base["ssid_bss"]["StaleBoth"],
            {"aa:11:00:00:00:01": 2412, "aa:11:00:00:00:02": 2437},
        )
        self.assertEqual(
            base["ssid_bss"]["BaselineOnlyPeer"],
            {"aa:44:00:00:00:01": 2412, "aa:44:00:00:00:02": 2437},
        )

    def test_classify_cipher_tiers(self):
        for strong in (
            "WPA3",
            "WPA3-SAE",
            "WPA2",
            "WPA2-PSK",
            "WPA2-EAP",
            "RSN",
            "RSN-PSK",
            "[WPA2-PSK-CCMP][RSN-PSK-CCMP][ESS]",
            "[RSN-SAE-CCMP][ESS]",
            "[WPA-PSK-TKIP][WPA2-PSK-CCMP][ESS]",
            "[RSN-OWE-CCMP][ESS]",
            "[wpa2-psk-ccmp][ess]",
        ):
            self.assertEqual(rf_watchdog._classify_cipher(strong), "strong", strong)

        for weak in (
            "OPEN",
            "WEP",
            "WPA-PSK",
            "WPA",
            "WPA-EAP",
            "[ESS]",
            "[ess]",
            "[ESS][WPS]",
            "[WEP][ESS]",
            "[WPA-PSK-TKIP][ESS]",
            "[WPA-PSK-CCMP][ESS]",
            "[IBSS]",
        ):
            self.assertEqual(rf_watchdog._classify_cipher(weak), "weak", weak)

        for unknown in (None, "", "   ", "?", "UNKNOWN", "[WPS]", "[]"):
            self.assertEqual(rf_watchdog._classify_cipher(unknown), "unknown", repr(unknown))

    def test_bssid_rename_evicts_prior_ssid_prunes_empty_and_suppresses_evil_twin(self):
        t0 = 1_700_000_000.0
        b_renamed = "bb:00:00:00:00:01"
        b_new_on_old = "aa:00:00:00:00:01"

        # Cycle 1: b_renamed broadcasts OldNet.
        self._insert_wifi([
            (b_renamed, "OldNet", 1, 2412, -50, "WPA2", "V", t0 - 60, t0),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["ssid_bss"], {"OldNet": {b_renamed: 2412}})
        self.assertEqual(base["bssids"][b_renamed]["ssid"], "OldNet")

        # Cycle 2: b_renamed changes SSID from OldNet to NewNet -> OldNet evicted & pruned, dirty=True.
        t1 = t0 + 10.0
        self._insert_wifi([
            (b_renamed, "NewNet", 1, 2412, -50, "WPA2", "V", t0 - 60, t1),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t1):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertNotIn("OldNet", base["ssid_bss"])
        self.assertEqual(base["ssid_bss"], {"NewNet": {b_renamed: 2412}})
        self.assertEqual(base["bssids"][b_renamed]["ssid"], "NewNet")
        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])

        # Cycle 3: unchanged -> dirty stays False, skips watchdog.json rewrite.
        t2 = t1 + 10.0
        with mock.patch("rf_watchdog.time.time", return_value=t2):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

        # Cycle 4: another AP appears on OldNet -> 0 EVIL_TWIN alerts/events.
        t3 = t2 + 10.0
        self._insert_wifi([
            (b_renamed, "NewNet", 1, 2412, -50, "WPA2", "V", t0 - 60, t3),
            (b_new_on_old, "OldNet", 1, 2412, -48, "OPEN", "V", t3, t3),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t3):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["ssid_bss"]["OldNet"], {b_new_on_old: 2412})
        self.assertEqual(base["ssid_bss"]["NewNet"], {b_renamed: 2412})
        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])

        # Cycle 5: simultaneous rename + new AP sorting BEFORE renamed BSSID in the same cycle.
        # (bssid, ssid) recency must prevent false EVIL_TWIN even before eviction runs.
        b_hi = "ff:00:00:00:00:01"
        b_lo = "01:00:00:00:00:01"
        t4 = t3 + 10.0
        self._insert_wifi([
            (b_hi, "SwapOld", 1, 2412, -50, "WPA2", "V", t4, t4),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t4):
            base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertEqual(base["ssid_bss"]["SwapOld"], {b_hi: 2412})

        t5 = t4 + 10.0
        self._insert_wifi([
            (b_hi, "SwapNew", 1, 2412, -50, "WPA2", "V", t4, t5),
            (b_lo, "SwapOld", 1, 2412, -50, "OPEN", "V", t5, t5),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t5):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["ssid_bss"]["SwapOld"], {b_lo: 2412})
        self.assertEqual(base["ssid_bss"]["SwapNew"], {b_hi: 2412})
        self.assertEqual(base["bssids"][b_hi]["ssid"], "SwapNew")
        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])

        # Cycle 6: temporary <hidden> report must not evict b_hi from SwapNew.
        t6 = t5 + 10.0
        self._insert_wifi([
            (b_hi, "<hidden>", 1, 2412, -50, "WPA2", "V", t4, t6),
        ])
        with mock.patch("rf_watchdog.time.time", return_value=t6):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertEqual(base["ssid_bss"]["SwapNew"], {b_hi: 2412})
        self.assertEqual(base["bssids"][b_hi]["ssid"], "SwapNew")

    def test_evil_twin_cross_channel_cipher_downgrades_and_guardrails(self):
        t0 = 1_700_000_000.0
        stale_ts = t0 - 600.0
        self._insert_wifi([
            # 1. Cross-channel 2.4 GHz (50 MHz apart): WPA2 vs OPEN -> MUST fire.
            ("10:00:00:00:00:01", "CorpOpen", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("10:00:00:00:00:02", "CorpOpen", 11, 2462, -48, "OPEN", "V", t0, t0),
            # 2. Cross-band (2.4 GHz vs 5 GHz): WPA3 vs WEP -> MUST fire.
            ("20:00:00:00:00:01", "CorpBand", 1, 2412, -45, "WPA3", "V", t0, t0),
            ("20:00:00:00:00:02", "CorpBand", 36, 5180, -48, "WEP", "V", t0, t0),
            # 3. wpa_supplicant / wifiscan bracketed flags >25 MHz: WPA2 vs [ESS] -> MUST fire.
            ("30:00:00:00:00:01", "CorpFlags", 1, 2412, -45, "[WPA2-PSK-CCMP][RSN-PSK-CCMP][ESS]", "V", t0, t0),
            ("30:00:00:00:00:02", "CorpFlags", 11, 2462, -48, "[ESS]", "V", t0, t0),
            # 4. WPA3 vs WPA-PSK >25 MHz -> MUST fire.
            ("40:00:00:00:00:01", "CorpWpa1", 1, 2412, -45, "[RSN-SAE-CCMP][ESS]", "V", t0, t0),
            ("40:00:00:00:00:02", "CorpWpa1", 11, 2462, -48, "WPA-PSK", "V", t0, t0),
            # 5. Legitimate multi-AP enterprise (both WPA2, 50 MHz apart) -> 0 alerts.
            ("50:00:00:00:00:01", "LegitWPA2", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("50:00:00:00:00:02", "LegitWPA2", 11, 2462, -48, "WPA2", "V", t0, t0),
            # 6. Legitimate WPA2 + WPA3 transition >25 MHz -> 0 alerts.
            ("60:00:00:00:00:01", "LegitTrans", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("60:00:00:00:00:02", "LegitTrans", 11, 2462, -48, "WPA3", "V", t0, t0),
            # 7. dumpsys fallback unknown cipher "?" vs WPA2 >25 MHz -> 0 alerts.
            ("70:00:00:00:00:01", "DumpsysNet", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("70:00:00:00:00:02", "DumpsysNet", 11, 2462, -48, "?", "V", t0, t0),
            # 8. Empty cipher vs WPA2 >25 MHz -> 0 alerts.
            ("80:00:00:00:00:01", "EmptyCipher", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("80:00:00:00:00:02", "EmptyCipher", 11, 2462, -48, "", "V", t0, t0),
            # 9. Two OPEN APs >25 MHz (no strong peer) -> 0 alerts.
            ("90:00:00:00:00:01", "PublicOpen", 1, 2412, -45, "OPEN", "V", t0, t0),
            ("90:00:00:00:00:02", "PublicOpen", 11, 2462, -48, "OPEN", "V", t0, t0),
            # 10. Stale OPEN peer (>300s old) vs active WPA2 >25 MHz -> 0 alerts.
            ("a0:00:00:00:00:01", "StaleOpen", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("a0:00:00:00:00:02", "StaleOpen", 11, 2462, -48, "OPEN", "V", stale_ts, stale_ts),
        ])

        executed_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(executed_sql.append)
            return c

        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracing_connect):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

        self.assertTrue(wrote)
        # Verify no per-BSSID SQLite queries were introduced.
        wifi_selects = [q for q in executed_sql if "from wifi" in q.lower()]
        self.assertEqual(len(wifi_selects), 1, wifi_selects)

        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        by_key = {a["key"]: a for a in evil_alerts}
        expected_keys = {
            "EVIL_TWIN:CorpOpen:10:00:00:00:00:01:10:00:00:00:00:02",
            "EVIL_TWIN:CorpBand:20:00:00:00:00:01:20:00:00:00:00:02",
            "EVIL_TWIN:CorpFlags:30:00:00:00:00:01:30:00:00:00:00:02",
            "EVIL_TWIN:CorpWpa1:40:00:00:00:00:01:40:00:00:00:00:02",
        }
        self.assertEqual(set(by_key.keys()), expected_keys)
        self.assertEqual(len(evil_alerts), 4)
        for a in evil_alerts:
            self.assertEqual(a["sev"], "HIGH")
        self.assertIn("OPEN", by_key["EVIL_TWIN:CorpOpen:10:00:00:00:00:01:10:00:00:00:00:02"]["data"])
        self.assertIn("WPA2", by_key["EVIL_TWIN:CorpOpen:10:00:00:00:00:01:10:00:00:00:00:02"]["data"])
        self.assertIn("WEP", by_key["EVIL_TWIN:CorpBand:20:00:00:00:00:01:20:00:00:00:00:02"]["data"])
        self.assertIn("WPA3", by_key["EVIL_TWIN:CorpBand:20:00:00:00:00:01:20:00:00:00:00:02"]["data"])
        self.assertIn("[ESS]", by_key["EVIL_TWIN:CorpFlags:30:00:00:00:00:01:30:00:00:00:00:02"]["data"])
        self.assertIn("WPA-PSK", by_key["EVIL_TWIN:CorpWpa1:40:00:00:00:00:01:40:00:00:00:00:02"]["data"])

        evil_events = self._fetch_events("EVIL_TWIN")
        self.assertEqual(len(evil_events), 4)

        # Cycle 2 with identical wifi rows -> deduplicated, 0 new alerts/events, dirty=False.
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0):
            base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote2)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "EVIL_TWIN"]), 4)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 4)

        # Even if alerts list is cleared within 900s cooldown, fresh() suppresses re-emission.
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 20.0):
            base, alerts_cleared, wrote3 = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertFalse(wrote3)
        self.assertEqual([a for a in alerts_cleared if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 4)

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
        self.assertEqual(wl_alerts[0]["key"], "WATCH:w:de:ad:be:ef:00:01")
        self.assertIn("w:de:ad:be:ef:00:01", wl_alerts[0]["data"])
        self.assertIn("back after", wl_alerts[0]["data"])
        self.assertNotIn("msg", wl_alerts[0])
        self.assertTrue(wrote)
        self.assertNotIn("w:stale:key", base["watch_state"])
        self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], now_ts - 10, places=3)

        wl_events = self._fetch_events("WATCHLIST_SEEN")
        self.assertEqual(len(wl_events), 1)
        self.assertEqual(wl_events[0][1], "watch")
        self.assertEqual(wl_events[0][2], "WATCHLIST_SEEN")
        self.assertEqual(wl_events[0][3], "w:de:ad:be:ef:00:01")

        # Verify no per-key SELECT last FROM wifi WHERE bssid=? queries were executed.
        per_key_queries = [q for q in executed_sql if "WHERE bssid" in q or "where bssid" in q]
        self.assertEqual(per_key_queries, [])

        # Next cycle with identical wifi timestamps and watch table should not mark dirty.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

    def test_watchlist_seen_ha_push_payload_and_cooldown_suppresses_duplicates(self):
        t0 = 1_700_000_000.0
        watched_bssid = "de:ad:be:ef:00:99"
        watched_key = "w:" + watched_bssid

        self._insert_wifi([
            (watched_bssid, "TargetNet", 1, 2412, -58, "WPA2", "V", t0 - 5000, t0 - 10),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", (watched_key, t0 - 5000))
        conn.commit()
        conn.close()

        pushes = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushes.append((entity, state, attrs))

        base = {
            "bssids": {
                watched_bssid: {"ssid": "TargetNet", "first": t0 - 5000},
            },
            "ssid_bss": {
                "TargetNet": {watched_bssid: 2412},
            },
            # 45m offline gap: (t0 - 10) - (t0 - 2710) == 2700s (45m)
            "watch_state": {
                watched_key: {"last": t0 - 2710},
            },
        }

        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=1000.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["key"], "WATCH:" + watched_key)
        self.assertEqual(wl_alerts[0]["data"], watched_key + " back after 45m offline")
        self.assertNotIn("msg", wl_alerts[0])

        # Verify HA outbox received populated data and key attributes for WATCHLIST_SEEN.
        wl_outbox = [r for r in self._fetch_outbox() if r[1] == "sensor.rfdeck_alert" and r[2] == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_outbox), 1)
        attrs = wl_outbox[0][3]
        self.assertEqual(attrs["sev"], "HIGH")
        self.assertEqual(attrs["key"], "WATCH:" + watched_key)
        self.assertEqual(attrs["data"], watched_key + " back after 45m offline")
        self.assertTrue(attrs["ts"])

        # Exactly one DB event logged on the fresh firing.
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 1)

        # Within 900s cooldown, simulate a second reappearance with a different offline duration (46m offline).
        # Cooldown must key on watched_key rather than the message text, suppressing both alert and DB event,
        # while still advancing base["watch_state"][watched_key]["last"].
        t1 = t0 + 60.0
        self._insert_wifi([
            (watched_bssid, "TargetNet", 1, 2412, -58, "WPA2", "V", t0 - 5000, t1 - 5),
        ])
        base["watch_state"][watched_key] = {"last": (t1 - 5) - 2760}  # 46m offline

        with mock.patch("rf_watchdog.time.time", return_value=t1), \
             mock.patch("rf_watchdog.time.monotonic", return_value=1060.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertAlmostEqual(base["watch_state"][watched_key]["last"], t1 - 5, places=3)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len([r for r in self._fetch_outbox() if r[1] == "sensor.rfdeck_alert" and r[2] == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 1)

        # After the 900s cooldown expires, a new reappearance fires both alert and DB event.
        t2 = t0 + 901.0
        self._insert_wifi([
            (watched_bssid, "TargetNet", 1, 2412, -58, "WPA2", "V", t0 - 5000, t2 - 5),
        ])
        base["watch_state"][watched_key] = {"last": (t2 - 5) - 2820}  # 47m offline

        with mock.patch("rf_watchdog.time.time", return_value=t2), \
             mock.patch("rf_watchdog.time.monotonic", return_value=1901.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        wl_alerts_after = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts_after), 2)
        self.assertEqual(wl_alerts_after[-1]["data"], watched_key + " back after 47m offline")
        self.assertEqual(wl_alerts_after[-1]["key"], "WATCH:" + watched_key)
        self.assertEqual(len([r for r in self._fetch_outbox() if r[1] == "sensor.rfdeck_alert" and r[2] == "WATCHLIST_SEEN"]), 2)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 2)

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

    def test_sqlite_connect_timeout_and_busy_timeout(self):
        connect_calls = []
        executed_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            conn = orig_connect(*args, **kwargs)
            conn.set_trace_callback(executed_sql.append)
            return conn

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracing_connect):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][0], (self.db_path,))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)
        self.assertTrue(
            any("PRAGMA busy_timeout=15000" in q for q in executed_sql),
            f"Expected PRAGMA busy_timeout=15000 in {executed_sql}",
        )

        # Also verify the live PRAGMA value on _open_db().
        conn = rf_watchdog._open_db(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
        finally:
            conn.close()

    def test_load_alerts_hydrates_valid_marks_pushed_and_handles_corrupt_files(self):
        # Missing file -> []
        self.assertEqual(rf_watchdog.load_alerts(self.out_path), [])

        # Empty file -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write("")
        self.assertEqual(rf_watchdog.load_alerts(self.out_path), [])

        # Corrupt JSON -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        self.assertEqual(rf_watchdog.load_alerts(self.out_path), [])

        # Non-dict JSON -> []
        for bad_payload in ([1, 2, 3], "string", 42, None):
            with open(self.out_path, "w", encoding="utf-8") as f:
                json.dump(bad_payload, f)
            self.assertEqual(rf_watchdog.load_alerts(self.out_path), [])

        # Non-list alerts field -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump({"alerts": "not-a-list"}, f)
        self.assertEqual(rf_watchdog.load_alerts(self.out_path), [])

        # Mixed valid and invalid alert items -> filters invalid and strips any legacy _pushed key
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "alerts": [
                        {"ts": "t1", "sev": "HIGH", "rule": "EVIL_TWIN", "key": "k1", "data": "d1"},
                        {"ts": "t2", "sev": "INFO", "rule": "NEW_BSSID", "data": "d2", "_pushed": 1234.5},
                        None,
                        123,
                        "bad",
                        {},
                        {"rule": ""},
                        {"rule": "   "},
                        {"rule": 999},
                    ],
                },
                f,
            )
        hydrated = rf_watchdog.load_alerts(self.out_path)
        self.assertEqual(len(hydrated), 2)
        self.assertEqual(hydrated[0]["rule"], "EVIL_TWIN")
        self.assertNotIn("_pushed", hydrated[0])
        self.assertEqual(hydrated[1]["rule"], "NEW_BSSID")
        self.assertNotIn("_pushed", hydrated[1])

    def test_restart_hydration_preserves_alerts_dedupes_evil_twin_and_skips_ha_push(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CafeWiFi", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
            ("aa:00:00:00:00:02", "CafeWiFi", 6, 2437, -48, "WPA2", "V", now_ts, now_ts),
        ])

        pushed = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushed.append((entity, state, attrs))

        # Initial run before restart: emits NEW_BSSID + EVIL_TWIN and writes BASE & OUT.
        base, dirty = rf_watchdog.load_base(self.base_path)
        alerts = rf_watchdog.load_alerts(self.out_path)
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "EVIL_TWIN"]), 1)
        outbox_c1 = self._fetch_outbox()
        self.assertEqual(len([r for r in outbox_c1 if r[1] == "sensor.rfdeck_alert" and r[2] == "EVIL_TWIN"]), 1)

        # Simulate daemon restart: reset in-memory ALERT_T and _hb, reload BASE and OUT.
        pushed.clear()
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._hb = 0
        restarted_base, restarted_dirty = rf_watchdog.load_base(self.base_path)
        restarted_alerts = rf_watchdog.load_alerts(self.out_path)
        self.assertEqual(len(restarted_alerts), len(alerts))

        # First cycle after restart: preserves prior alerts, emits no duplicate EVIL_TWIN, zero new outbox rows.
        restarted_base, restarted_alerts, _ = rf_watchdog.run_cycle(
            restarted_base, restarted_alerts, dirty=restarted_dirty
        )
        evil_alerts = [a for a in restarted_alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)
        self.assertEqual(len(self._fetch_outbox()), len(outbox_c1))
        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert"]
        self.assertEqual(alert_pushes, [])

        with open(self.out_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(len([a for a in persisted["alerts"] if a.get("rule") == "EVIL_TWIN"]), 1)
        self.assertEqual(len(persisted["alerts"]), len(alerts))
        self.assertTrue(all("_pushed" not in a for a in persisted["alerts"]))

        # WD_RESET must still clear both baseline and hydrated alerts.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM wifi")
        conn.commit()
        conn.close()
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        restarted_base, restarted_alerts, wrote = rf_watchdog.run_cycle(
            restarted_base, restarted_alerts, dirty=False
        )
        self.assertTrue(wrote)
        self.assertEqual(restarted_base, {"bssids": {}, "ssid_bss": {}})
        self.assertEqual(len(restarted_alerts), 1)
        self.assertEqual(restarted_alerts[0]["rule"], "BASELINE")

    def test_main_loop_recovers_from_sqlite_and_os_errors_with_bounded_backoff(self):
        import io

        initial_base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "KeepNet", "first": 1.0}}, "ssid_bss": {}}
        initial_alerts = [{"ts": "t0", "sev": "HIGH", "rule": "EVIL_TWIN", "key": "k0", "data": "d0", "_pushed": 1.0}]
        call_args = []
        sleeps = []
        stderr_buf = io.StringIO()

        def flaky_run_cycle(base, alerts, dirty=False):
            call_args.append((dict(base["bssids"]), list(alerts), dirty))
            idx = len(call_args)
            if idx <= 2:
                raise sqlite3.OperationalError("database is locked")
            if idx <= 6:
                raise OSError("transient io error")
            return base, alerts, False

        def fake_sleep(sec):
            sleeps.append(sec)
            if len(sleeps) >= 8:
                raise KeyboardInterrupt()

        with mock.patch("rf_watchdog.load_base", return_value=(initial_base, True)), \
             mock.patch("rf_watchdog.load_alerts", return_value=list(initial_alerts)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=flaky_run_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(KeyboardInterrupt):
                rf_watchdog.main()

        # 6 errors -> 5, 10, 20, 40, 60, 60; then 2 successes -> CYCLE, CYCLE (stops on 8th sleep).
        self.assertEqual(sleeps, [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, rf_watchdog.CYCLE, rf_watchdog.CYCLE])
        # All 7 calls before success saw preserved base, alerts, and dirty=True; 8th call saw dirty=False.
        for i in range(7):
            self.assertEqual(call_args[i][0], initial_base["bssids"])
            self.assertEqual(call_args[i][1], initial_alerts)
            self.assertTrue(call_args[i][2], f"dirty should stay True on attempt {i + 1}")
        self.assertFalse(call_args[7][2], "dirty should reset to False after successful cycle")

        err_output = stderr_buf.getvalue()
        self.assertIn("OperationalError", err_output)
        self.assertIn("database is locked", err_output)
        self.assertIn("OSError", err_output)
        self.assertIn("transient io error", err_output)

        # SystemExit must also propagate cleanly without being swallowed.
        with mock.patch("rf_watchdog.load_base", return_value=(initial_base, False)), \
             mock.patch("rf_watchdog.load_alerts", return_value=[]), \
             mock.patch("rf_watchdog.run_cycle", side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit):
                rf_watchdog.main()

    def test_combined_new_bssid_and_mib_change_in_wal_uses_single_timeout15_connection(self):
        # Put database into WAL mode (matching rf_collector.py) to reproduce the former self-deadlock.
        conn = sqlite3.connect(self.db_path)
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        conn.close()
        self.assertEqual(mode.lower(), "wal")

        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:99", "DeadlockNet", 1, 2412, -48, "WPA2", "Vendor", now_ts, now_ts),
        ])
        old_fp = {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}
        new_fp = {"dl_bw": 100, "phich": 2, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        base = {"bssids": {}, "ssid_bss": {}, "mib": dict(old_fp)}
        connect_calls = []
        orig_connect = sqlite3.connect

        def tracked_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracked_connect):
            t0 = time.monotonic()
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 2.0, f"run_cycle took {elapsed:.3f}s (possible SQLite lock contention)")
        self.assertEqual(len(connect_calls), 1, f"expected 1 sqlite3.connect call, got {connect_calls}")
        self.assertEqual(connect_calls[0][0], (self.db_path,))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        self.assertTrue(wrote)
        self.assertEqual(base["mib"], new_fp)
        self.assertTrue(any(a.get("rule") == "NEW_BSSID" for a in alerts))
        self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

        new_bssid_events = self._fetch_events("NEW_BSSID")
        reconfig_events = self._fetch_events("CELL_RECONFIG")
        self.assertEqual(len(new_bssid_events), 1)
        self.assertEqual(len(reconfig_events), 1)
        self.assertEqual(reconfig_events[0][1], "watchdog")
        self.assertEqual(json.loads(reconfig_events[0][3]), new_fp)

        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["mib"], new_fp)

    def test_mib_obs_missing_or_invalid_json_ignored_but_db_errors_propagate(self):
        # Missing MIB_OBS file should be ignored cleanly.
        base = {"bssids": {}, "ssid_bss": {}, "mib": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}}
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertFalse(wrote)
        self.assertEqual([a for a in alerts if a.get("rule") == "CELL_RECONFIG"], [])

        # Invalid JSON in MIB_OBS should be ignored cleanly.
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertEqual([a for a in alerts if a.get("rule") == "CELL_RECONFIG"], [])

        # Database OperationalError during CELL_RECONFIG insert must not be swallowed, and db must close.
        new_fp = {"dl_bw": 100, "phich": 1, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        closed = {"count": 0}
        orig_connect = sqlite3.connect

        class FailingReconfigConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                if "CELL_RECONFIG" in params:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, params)

            def commit(self):
                return self._conn.commit()

            def close(self):
                closed["count"] += 1
                return self._conn.close()

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingReconfigConn(orig_connect(*a, **kw))):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertEqual(closed["count"], 1)

    def test_main_recovers_from_sqlite_operational_error_preserving_state(self):
        import io

        class StopLoop(Exception):
            pass

        initial_base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Home", "first": 1.0}}, "ssid_bss": {}}
        seen_calls = []
        sleep_calls = []

        def fake_run_cycle(base, alerts, dirty=False):
            seen_calls.append((dict(base), list(alerts), dirty, dict(rf_watchdog.ALERT_T)))
            if len(seen_calls) == 1:
                # Populate alerts and ALERT_T on cycle 1; dirty starts True and succeeds.
                rf_watchdog.fresh("TEST_RULE", "k1")
                alerts.append({"ts": "t1", "sev": "INFO", "rule": "TEST_RULE", "data": "d1"})
                return base, alerts, True
            if len(seen_calls) == 2:
                # Cycle 2 hits transient SQLite lock contention.
                raise sqlite3.OperationalError("database is locked")
            # Cycle 3 succeeds after recovery.
            return base, alerts, False

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 3:
                raise StopLoop()

        stderr_buf = io.StringIO()
        with mock.patch("rf_watchdog.load_base", return_value=(initial_base, True)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=fake_run_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.LOOP_BACKOFF_BASE, rf_watchdog.CYCLE])
        self.assertIn("database is locked", stderr_buf.getvalue())
        # Cycle 3 must still have the alerts and ALERT_T cooldown from cycle 1.
        self.assertEqual(len(seen_calls[2][1]), 1)
        self.assertEqual(seen_calls[2][1][0]["rule"], "TEST_RULE")
        self.assertTrue(len(seen_calls[2][3]) >= 1)

        # Also verify pending dirty=True is preserved when cycle 1 itself fails with OperationalError.
        dirty_calls = []
        sleep_calls.clear()

        def failing_first_cycle(base, alerts, dirty=False):
            dirty_calls.append(dirty)
            if len(dirty_calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return base, alerts, True

        def fake_sleep_two(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 2:
                raise StopLoop()

        stderr_buf2 = io.StringIO()
        with mock.patch("rf_watchdog.load_base", return_value=(dict(initial_base), True)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=failing_first_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep_two), \
             mock.patch("sys.stderr", stderr_buf2):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(dirty_calls, [True, True])
        self.assertEqual(sleep_calls, [rf_watchdog.LOOP_BACKOFF_BASE, rf_watchdog.CYCLE])
        self.assertIn("database is locked", stderr_buf2.getvalue())

    def test_failed_commit_leaves_state_unmodified_and_next_cycle_commits_all_events(self):
        import copy

        now_ts = time.time()
        self._insert_wifi([
            ("de:ad:be:ef:00:01", "WatchedNet", 1, 2412, -55, "WPA2", "V", now_ts - 3600, now_ts - 10),
            ("aa:00:00:00:00:01", "CafeWiFi", 1, 2412, -45, "OPEN", "V", now_ts, now_ts),
            ("aa:00:00:00:00:02", "CafeWiFi", 6, 2437, -48, "WPA2", "V", now_ts, now_ts),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:01", now_ts - 4000))
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 101, "tac": 202, "earfcn": 1950, "t": now_ts}]}, f)
        old_fp = {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}
        new_fp = {"dl_bw": 100, "phich": 2, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        base = {
            "bssids": {"de:ad:be:ef:00:01": {"ssid": "WatchedNet", "first": now_ts - 3600}},
            "ssid_bss": {"WatchedNet": {"de:ad:be:ef:00:01": 2412}},
            "watch_state": {"w:de:ad:be:ef:00:01": {"last": now_ts - 2500}},
            "mib": dict(old_fp),
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(base, f)

        alerts = [{"ts": "t0", "sev": "INFO", "rule": "EXISTING", "data": "prior"}]
        rf_watchdog.ALERT_T["EXISTING|seed"] = 123.0
        rf_watchdog._hb = 5

        base_before = copy.deepcopy(base)
        alerts_before = copy.deepcopy(alerts)
        alert_t_before = dict(rf_watchdog.ALERT_T)

        pushed = []
        wakes = []
        rf_watchdog.ha_push = lambda *args, **kwargs: pushed.append((args, kwargs))
        rf_watchdog.wake_ha_worker = lambda: wakes.append(True) or True

        orig_connect = sqlite3.connect

        class FailingCommitConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                return self._conn.execute(sql, params)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                return self._conn.close()

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingCommitConn(orig_connect(*a, **kw))):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)

        # Caller inputs, module globals, disk files, DB events/outbox, and HA pushes/wakes must be untouched.
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, alerts_before)
        self.assertEqual(rf_watchdog.ALERT_T, alert_t_before)
        self.assertEqual(rf_watchdog._hb, 5)
        self.assertEqual(pushed, [])
        self.assertEqual(wakes, [])
        self.assertEqual(self._fetch_events(), [])
        self.assertEqual(self._fetch_outbox(), [])
        self.assertFalse(os.path.exists(self.out_path))
        with open(self.base_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), base_before)

        # Next healthy cycle must re-evaluate and commit all 6 event types, enqueue ha_outbox, and update watchdog.json.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(rf_watchdog._hb, 6)
        self.assertEqual(len(wakes), 1)
        self.assertTrue(len(self._fetch_outbox()) > 0)

        kinds = {row[2] for row in self._fetch_events()}
        self.assertEqual(
            kinds,
            {"WATCHLIST_SEEN", "NEW_BSSID", "EVIL_TWIN", "CIPHER_OPEN", "NEW_CELL", "CELL_RECONFIG"},
        )
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertIn("aa:00:00:00:00:01", persisted["bssids"])
        self.assertIn("aa:00:00:00:00:02", persisted["bssids"])
        self.assertIn("101:202", persisted["cells"])
        self.assertEqual(persisted["mib"], new_fp)
        self.assertAlmostEqual(persisted["watch_state"]["w:de:ad:be:ef:00:01"]["last"], now_ts - 10, places=3)

    def test_failed_insert_in_watchlist_and_mid_cycle_propagates_and_rolls_back(self):
        import copy

        now_ts = time.time()
        self._insert_wifi([
            ("de:ad:be:ef:00:01", "WatchedNet", 1, 2412, -55, "WPA2", "V", now_ts - 3600, now_ts - 10),
            ("aa:00:00:00:00:09", "NewNet", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:01", now_ts - 4000))
        conn.commit()
        conn.close()

        base = {
            "bssids": {"de:ad:be:ef:00:01": {"ssid": "WatchedNet", "first": now_ts - 3600}},
            "ssid_bss": {"WatchedNet": {"de:ad:be:ef:00:01": 2412}},
            "watch_state": {"w:de:ad:be:ef:00:01": {"last": now_ts - 2500}},
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(base, f)

        base_before = copy.deepcopy(base)
        alerts = []
        pushed = []
        rf_watchdog.ha_push = lambda *args, **kwargs: pushed.append((args, kwargs))
        orig_connect = sqlite3.connect

        class FailingInsertConn:
            def __init__(self, real_conn, fail_kind):
                self._conn = real_conn
                self._fail_kind = fail_kind

            def execute(self, sql, params=()):
                if self._fail_kind in params:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, params)

            def commit(self):
                return self._conn.commit()

            def close(self):
                return self._conn.close()

        # 1) OperationalError on WATCHLIST_SEEN insert must propagate (not be swallowed).
        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingInsertConn(orig_connect(*a, **kw), "WATCHLIST_SEEN")):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, [])
        self.assertEqual(rf_watchdog.ALERT_T, {})
        self.assertEqual(rf_watchdog._hb, 0)
        self.assertEqual(pushed, [])
        self.assertEqual(self._fetch_events(), [])

        # 2) OperationalError on NEW_BSSID insert must roll back earlier WATCHLIST_SEEN insert too (single transaction).
        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingInsertConn(orig_connect(*a, **kw), "NEW_BSSID")):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, [])
        self.assertEqual(rf_watchdog.ALERT_T, {})
        self.assertEqual(rf_watchdog._hb, 0)
        self.assertEqual(pushed, [])
        self.assertEqual(self._fetch_events(), [])
        with open(self.base_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), base_before)

    def test_wd_reset_survives_operational_error_and_clears_on_next_healthy_cycle(self):
        import copy

        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "ExistingNet", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
        ])
        base = {
            "bssids": {
                "aa:bb:cc:dd:ee:01": {"ssid": "ExistingNet", "first": now_ts},
                "aa:bb:cc:dd:ee:02": {"ssid": "OldNet", "first": now_ts - 1000},
            },
            "ssid_bss": {
                "ExistingNet": {"aa:bb:cc:dd:ee:01": 2412},
                "OldNet": {"aa:bb:cc:dd:ee:02": 2462},
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(now_ts))

        base_before = copy.deepcopy(base)
        alerts = []
        pushed = []
        rf_watchdog.ha_push = lambda *args, **kwargs: pushed.append((args, kwargs))
        orig_connect = sqlite3.connect

        class FailingCommitConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                return self._conn.execute(sql, params)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                return self._conn.close()

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingCommitConn(orig_connect(*a, **kw))):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)

        # WD_RESET must remain on disk and baseline must be preserved.
        self.assertTrue(os.path.exists(self.wd_reset_path))
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, [])
        self.assertEqual(rf_watchdog._hb, 0)
        self.assertEqual(pushed, [])
        with open(self.base_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), base_before)

        # Next healthy cycle applies WD_RESET, clears OldNet, persists BASE, and unlinks WD_RESET.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertNotIn("aa:bb:cc:dd:ee:02", base["bssids"])
        self.assertIn("aa:bb:cc:dd:ee:01", base["bssids"])
        self.assertTrue(any(a.get("rule") == "BASELINE" for a in alerts))
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertNotIn("aa:bb:cc:dd:ee:02", persisted["bssids"])

    def test_wd_reset_clears_alert_cooldowns_and_reemits_evil_twin(self):
        t1 = 1_700_000_000.0
        t2 = t1 + 30.0  # Well within the 900s fresh() cooldown window
        m1 = 1000.0
        m2 = m1 + 30.0
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CorpWiFi", 1, 2412, -45, "WPA2", "V", t1, t1),
            ("aa:00:00:00:00:02", "CorpWiFi", 6, 2437, -48, "WPA2", "V", t1, t1),
        ])

        expected_key = "EVIL_TWIN:CorpWiFi:aa:00:00:00:00:01:aa:00:00:00:00:02"
        base = {"bssids": {}, "ssid_bss": {}}
        with mock.patch("rf_watchdog.time.time", return_value=t1), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m1):
            base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        evil_c1 = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_c1), 1)
        self.assertEqual(evil_c1[0]["key"], expected_key)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)
        evil_cooldown_key, first_cooldown_ts = next(iter(rf_watchdog.ALERT_T.items()))
        self.assertEqual(first_cooldown_ts, m1)

        # Add an unrelated prior cooldown entry to verify WD_RESET clears stale entries too.
        rf_watchdog.ALERT_T["CELL_RECONFIG|stale"] = m1

        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(t2))

        with mock.patch("rf_watchdog.time.time", return_value=t2), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m2):
            base, alerts_reset, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertTrue(any(a.get("rule") == "BASELINE" for a in alerts_reset))
        evil_c2 = [a for a in alerts_reset if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_c2), 1)
        self.assertEqual(evil_c2[0]["key"], expected_key)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 2)
        self.assertEqual(rf_watchdog.ALERT_T, {evil_cooldown_key: m2})

    def test_fresh_monotonic_survives_backward_wall_clock_step_and_low_uptime(self):
        # Freshly booted device with monotonic uptime < 900s must still allow initial alert.
        with mock.patch("rf_watchdog.time.monotonic", return_value=10.0), \
             mock.patch("rf_watchdog.time.time", return_value=1_700_000_000.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "boot-key"))
        # Zero monotonic clock edge case.
        rf_watchdog.ALERT_T.clear()
        with mock.patch("rf_watchdog.time.monotonic", return_value=0.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "zero-key"))
        with mock.patch("rf_watchdog.time.monotonic", return_value=10.0):
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "zero-key"))

        # Simulate a -3600s SNTP backward wall-clock step while monotonic time advances past 900s.
        rf_watchdog.ALERT_T.clear()
        wall_t0 = 1_700_000_000.0
        mono_t0 = 5000.0
        with mock.patch("rf_watchdog.time.time", return_value=wall_t0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=mono_t0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "sntp-step-key"))

        # Still inside 900s monotonic cooldown even if wall clock jumped backward by 3600s.
        with mock.patch("rf_watchdog.time.time", return_value=wall_t0 - 3600.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=mono_t0 + 899.0):
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "sntp-step-key"))

        # Once monotonic cooldown (900s) elapses, alert fires even though wall clock is still -3600s behind.
        with mock.patch("rf_watchdog.time.time", return_value=wall_t0 - 2700.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=mono_t0 + 900.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "sntp-step-key"))

    def test_fresh_evicts_100_expired_keys_from_alert_t(self):
        m0 = 10_000.0
        with mock.patch("rf_watchdog.time.monotonic", return_value=m0):
            for i in range(100):
                self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", f"expired-key-{i}"))
        self.assertEqual(len(rf_watchdog.ALERT_T), 100)

        # Advance monotonic clock past the 900s cooldown and call fresh() once.
        m1 = m0 + 901.0
        with mock.patch("rf_watchdog.time.monotonic", return_value=m1):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "new-key"))
        # All 100 expired keys must have been evicted, leaving only the newly inserted key.
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)
        self.assertEqual(next(iter(rf_watchdog.ALERT_T.values())), m1)

        # Also verify expired keys are evicted even when fresh() returns False for an active key.
        with mock.patch("rf_watchdog.time.monotonic", return_value=m1 + 500.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "active-key"))
        self.assertEqual(len(rf_watchdog.ALERT_T), 2)
        with mock.patch("rf_watchdog.time.monotonic", return_value=m1 + 901.0):
            # "new-key" is now expired (901s old), while "active-key" is 401s old (still suppressed).
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "active-key"))
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)

    def test_wd_reset_clears_alert_t_and_allows_immediate_evil_twin_and_cell_reconfig(self):
        t0 = 1_700_000_000.0
        m0 = 2000.0
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CorpWiFi", 1, 2412, -45, "WPA2", "V", t0, t0),
            ("aa:00:00:00:00:02", "CorpWiFi", 6, 2437, -48, "WPA2", "V", t0, t0),
        ])
        fp1 = {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}
        fp2 = {"dl_bw": 100, "phich": 2, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp2}, f)

        base = {"bssids": {}, "ssid_bss": {}, "mib": dict(fp1)}
        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m0):
            base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertEqual(len([a for a in alerts if a.get("rule") == "EVIL_TWIN"]), 1)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "CELL_RECONFIG"]), 1)
        self.assertEqual(len(rf_watchdog.ALERT_T), 2)

        # Trigger WD_RESET 10s later (well inside 900s cooldown) with MIB restored to fp1.
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp1}, f)
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write("reset")

        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m0 + 10.0):
            base, alerts_after_reset, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)

        # EVIL_TWIN fires immediately on the reset cycle, and stale CELL_RECONFIG cooldown was cleared.
        self.assertEqual(len([a for a in alerts_after_reset if a.get("rule") == "EVIL_TWIN"]), 1)
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)
        self.assertTrue(all(k.startswith("EVIL_TWIN|") for k in rf_watchdog.ALERT_T))

        # 10s later (still well within 900s cooldown of original CELL_RECONFIG), fp1 -> fp2 fires immediately.
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp2}, f)
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 20.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m0 + 20.0):
            base, alerts_reconfig, _ = rf_watchdog.run_cycle(base, alerts_after_reset, dirty=False)

        reconfig_alerts = [a for a in alerts_reconfig if a.get("rule") == "CELL_RECONFIG"]
        self.assertEqual(len(reconfig_alerts), 1)

    def test_now_emits_strict_rfc3339_milliseconds_with_timezone_colon(self):
        ts = rf_watchdog.now()
        self.assertRegex(
            ts,
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$",
        )
        parsed = datetime.fromisoformat(ts)
        self.assertIsNotNone(parsed.tzinfo)

        # Verify emitted watchdog_state.json preserves schema and uses RFC 3339 millisecond timestamps.
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:10", "TestNet", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
        ])
        rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
        with open(self.out_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(
            set(state.keys()),
            {"ts", "watch", "rules_active", "alerts", "baseline_bssids"},
        )
        self.assertRegex(
            state["ts"],
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$",
        )
        self.assertTrue(state["alerts"])
        for a in state["alerts"]:
            self.assertRegex(
                a["ts"],
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$",
            )

        # Verify JavaScript Date.parse() accepts the emitted timestamp when node is available.
        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "-e", "const ms = Date.parse(process.argv[1]); if (!Number.isFinite(ms)) process.exit(1); console.log(ms);", ts],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Date.parse failed for {ts}: {proc.stderr}")
            self.assertEqual(int(proc.stdout.strip()), int(round(parsed.timestamp() * 1000)))

    def test_wd_reset_preserves_alert_cooldowns_on_operational_error_rollback(self):
        import copy

        t1 = 1_700_000_000.0
        t2 = t1 + 30.0
        t3 = t1 + 60.0
        m1 = 1000.0
        m2 = m1 + 30.0
        m3 = m1 + 60.0
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CorpWiFi", 1, 2412, -45, "WPA2", "V", t1, t1),
            ("aa:00:00:00:00:02", "CorpWiFi", 6, 2437, -48, "WPA2", "V", t1, t1),
        ])

        base = {"bssids": {}, "ssid_bss": {}}
        with mock.patch("rf_watchdog.time.time", return_value=t1), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m1):
            base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        rf_watchdog.ALERT_T["WATCHLIST_SEEN|prior"] = m1
        alert_t_before = dict(rf_watchdog.ALERT_T)
        base_before = copy.deepcopy(base)
        alerts_before = copy.deepcopy(alerts)

        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(t2))

        pushed = []
        rf_watchdog.ha_push = lambda *args, **kwargs: pushed.append((args, kwargs))
        orig_connect = sqlite3.connect

        class FailingCommitConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                return self._conn.execute(sql, params)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                return self._conn.close()

        with mock.patch("rf_watchdog.time.time", return_value=t2), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m2), \
             mock.patch(
                 "rf_watchdog.sqlite3.connect",
                 side_effect=lambda *a, **kw: FailingCommitConn(orig_connect(*a, **kw)),
             ):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)

        # Failed WD_RESET cycle must leave ALERT_T, WD_RESET, base, and alerts intact.
        self.assertTrue(os.path.exists(self.wd_reset_path))
        self.assertEqual(rf_watchdog.ALERT_T, alert_t_before)
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, alerts_before)
        self.assertEqual(pushed, [])
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)

        # Next healthy cycle applies WD_RESET, clears stale cooldowns, and re-emits EVIL_TWIN.
        with mock.patch("rf_watchdog.time.time", return_value=t3), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m3):
            base, alerts_after, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertNotIn("WATCHLIST_SEEN|prior", rf_watchdog.ALERT_T)
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)
        self.assertEqual(next(iter(rf_watchdog.ALERT_T.values())), m3)
        evil_after = [a for a in alerts_after if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_after), 1)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 2)

    def test_wd_reset_replaced_mid_cycle_is_preserved_for_next_cycle(self):
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write("reset-1")

        orig_replace = os.replace
        replaced_mid_cycle = {"done": False}

        def replace_with_mid_cycle_reset(src, dst):
            res = orig_replace(src, dst)
            if dst == self.base_path and not replaced_mid_cycle["done"]:
                replaced_mid_cycle["done"] = True
                tmp_reset = self.wd_reset_path + ".new"
                with open(tmp_reset, "w", encoding="utf-8") as rf:
                    rf.write("reset-2-newer")
                orig_replace(tmp_reset, self.wd_reset_path)
            return res

        base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Old", "first": 1.0}}, "ssid_bss": {}}
        with mock.patch("rf_watchdog.os.replace", side_effect=replace_with_mid_cycle_reset):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        self.assertTrue(os.path.exists(self.wd_reset_path), "mid-cycle newer WD_RESET must not be unlinked")

        # Next cycle consumes and unlinks the newer WD_RESET.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))

    def test_main_recovers_from_transient_os_error_preserving_state_and_dirty(self):
        import io

        class StopLoop(Exception):
            pass

        initial_base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Home", "first": 1.0}}, "ssid_bss": {}}
        seen_calls = []
        sleep_calls = []

        def fake_run_cycle(base, alerts, dirty=False):
            seen_calls.append((dict(base), list(alerts), dirty))
            if len(seen_calls) == 1:
                raise OSError("No space left on device")
            if len(seen_calls) == 2:
                next_alerts = list(alerts) + [{"ts": "t1", "sev": "INFO", "rule": "TEST_RULE", "data": "d1"}]
                return base, next_alerts, True
            if len(seen_calls) == 3:
                raise OSError("temporary write failure")
            return base, alerts, False

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 4:
                raise StopLoop()

        stderr_buf = io.StringIO()
        with mock.patch("rf_watchdog.load_base", return_value=(initial_base, True)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=fake_run_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(len(seen_calls), 4)
        # Cycle 1 failed with OSError -> dirty=True preserved for cycle 2.
        self.assertEqual([c[2] for c in seen_calls], [True, True, False, False])
        # Cycle 3 failed with OSError -> alerts from cycle 2 preserved for cycle 4.
        self.assertEqual(len(seen_calls[3][1]), 1)
        self.assertEqual(seen_calls[3][1][0]["rule"], "TEST_RULE")
        self.assertEqual(
            sleep_calls,
            [rf_watchdog.LOOP_BACKOFF_BASE, rf_watchdog.CYCLE, rf_watchdog.LOOP_BACKOFF_BASE, rf_watchdog.CYCLE],
        )
        self.assertIn("No space left on device", stderr_buf.getvalue())
        self.assertIn("temporary write failure", stderr_buf.getvalue())

    def test_new_cell_enriches_event_with_canonical_lte_key_while_preserving_pci_tac_baseline(self):
        now_ts = time.time()
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cells": [
                        {"pci": 101, "tac": 202, "earfcn": 1950, "t": now_ts},
                        {"pci": 102, "tac": None, "earfcn": None, "t": now_ts},
                        {"pci": 103, "tac": 303, "earfcn": 5180, "t": now_ts},
                    ]
                },
                f,
            )

        # Pre-seed existing watchdog.json baseline containing 103:303 to verify no duplicate flood on upgrade.
        base = {
            "bssids": {},
            "ssid_bss": {},
            "cells": {"103:303": now_ts - 3600},
        }
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertTrue(wrote)

        # Baseline cells keys remain pci:tac / pci:?
        self.assertIn("101:202", base["cells"])
        self.assertIn("102:?", base["cells"])
        self.assertIn("103:303", base["cells"])

        # Only 101 and 102 emit NEW_CELL (103 was already in legacy baseline).
        new_cell_events = self._fetch_events("NEW_CELL")
        self.assertEqual(len(new_cell_events), 2)
        event_data = [row[3] for row in new_cell_events]
        self.assertEqual(event_data, ["L:101:1950", "102:?"])

        # Second cycle against persisted base must not emit duplicate NEW_CELL rows.
        base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote2)
        self.assertEqual(len(self._fetch_events("NEW_CELL")), 2)

    def test_cell_reconfig_enriches_json_with_pci_and_earfcn_from_cells_and_mib_obs(self):
        now_ts = time.time()
        old_fp = {
            "dl_bw": "n50",
            "phich": "oneSixth",
            "sched_br": 0,
            "siunchanged": None,
            "part_earfcn": "1",
        }
        new_fp = {
            "dl_bw": "n100",
            "phich": "half",
            "sched_br": 0,
            "siunchanged": None,
            "part_earfcn": "2",
        }
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump(
                {"cells": [{"pci": 101, "tac": 202, "earfcn": 5180, "t": now_ts}]},
                f,
            )
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        base = {"bssids": {}, "ssid_bss": {}, "cells": {"101:202": now_ts - 100}, "mib": dict(old_fp)}
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertTrue(wrote)
        # base["mib"] must stay un-enriched for baseline diff compatibility.
        self.assertEqual(base["mib"], new_fp)

        reconfigs = self._fetch_events("CELL_RECONFIG")
        self.assertEqual(len(reconfigs), 1)
        payload = json.loads(reconfigs[0][3])
        for k, v in new_fp.items():
            self.assertEqual(payload[k], v)
        self.assertEqual(payload["pci"], 101)
        self.assertEqual(payload["earfcn"], 5180)

        # Now verify MIB_OBS top-level pci/earfcn takes precedence when present.
        fp3 = dict(new_fp, dl_bw="n75")
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp3, "pci": 202, "earfcn": 1950}, f)
        base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote2)
        self.assertEqual(base["mib"], fp3)
        reconfigs2 = self._fetch_events("CELL_RECONFIG")
        self.assertEqual(len(reconfigs2), 2)
        payload2 = json.loads(reconfigs2[1][3])
        self.assertEqual(payload2["pci"], 202)
        self.assertEqual(payload2["earfcn"], 1950)
        self.assertEqual(payload2["part_earfcn"], "2")

    def test_watchlist_seen_emits_lte_and_wifi_keys_with_frequency_bearing_payloads(self):
        t0 = 1_700_000_000.0
        bssid = "de:ad:be:ef:11:22"
        self._insert_wifi([
            (bssid, "WatchWifi", 6, 2437, -55, "WPA2", "V", t0 - 5000, t0 - 15),
        ])
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cells": [
                        {"pci": 101, "tac": 202, "earfcn": 1950, "t": t0 - 10},
                        {"pci": 202, "tac": 303, "earfcn": 5180, "t": t0 - 12},
                    ]
                },
                f,
            )
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:" + bssid, t0 - 5000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("L:101:1950", t0 - 5000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:202", t0 - 5000))
        conn.commit()
        conn.close()

        base = {
            "bssids": {bssid: {"ssid": "WatchWifi", "first": t0 - 5000}},
            "ssid_bss": {"WatchWifi": {bssid: 2437}},
            "cells": {"101:202": t0 - 5000, "202:303": t0 - 5000},
            "watch_state": {
                "w:" + bssid: {"last": t0 - 2500},
                "L:101:1950": {"last": t0 - 2500},
                "c:202": {"last": t0 - 2500},
            },
        }
        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        wl_events = self._fetch_events("WATCHLIST_SEEN")
        self.assertEqual(len(wl_events), 3)
        ev_data = {row[3] for row in wl_events}
        self.assertEqual(ev_data, {"w:" + bssid, "L:101:1950", "L:202:5180"})
        # watch_state retains original watched keys
        self.assertAlmostEqual(base["watch_state"]["L:101:1950"]["last"], t0 - 10, places=3)
        self.assertAlmostEqual(base["watch_state"]["c:202"]["last"], t0 - 12, places=3)


class TestRfWatchdogHaPush(unittest.TestCase):
    def setUp(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_ha_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")
        self.token_path = os.path.join(self.tmpdir, "ha_token")

        _init_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)
        with open(self.token_path, "w", encoding="utf-8") as f:
            f.write("test-secret-token\n")

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "HA_URL": rf_watchdog.HA_URL,
            "HA_OK": rf_watchdog.HA_OK,
            "HA_TOKEN_FILE": rf_watchdog.HA_TOKEN_FILE,
            "HA_TIMEOUT": rf_watchdog.HA_TIMEOUT,
            "HA_QUEUE_MAX": rf_watchdog.HA_QUEUE_MAX,
            "HA_BACKOFF_BASE": rf_watchdog.HA_BACKOFF_BASE,
            "HA_BACKOFF_MAX": rf_watchdog.HA_BACKOFF_MAX,
            "HA_OUTBOX_MAX_ROWS": rf_watchdog.HA_OUTBOX_MAX_ROWS,
            "HA_OUTBOX_MAX_AGE_S": rf_watchdog.HA_OUTBOX_MAX_AGE_S,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.HA_TOKEN_FILE = self.token_path
        rf_watchdog.HA_OK = os.path.join(self.tmpdir, "ha_ok")
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_ha_deliver_touches_ha_ok_on_success(self):
        ha_ok = os.path.join(self.tmpdir, "ha_ok")
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = b"{}"
        resp.status = 200
        with mock.patch.object(rf_watchdog, "HA_OK", ha_ok, create=True), \
             mock.patch("rf_watchdog.urllib.request.urlopen", return_value=resp):
            rf_watchdog._ha_deliver("sensor.rfdeck_link", "LIVE", {})
        self.assertTrue(os.path.exists(ha_ok))

    def test_default_ha_url_env_override_and_trailing_slash_stripping(self):
        self.assertEqual(self._orig_attrs["HA_URL"], "http://192.168.137.1:8123")
        self.assertNotIn("172.20.10.8", self._orig_attrs["HA_URL"])
        self.assertEqual(self._orig_attrs["HA_TOKEN_FILE"], "/root/deck/ha_token")

        env = dict(os.environ)
        env["HA_URL"] = "http://10.0.0.55:8123/"
        proc = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import rf_watchdog; print(rf_watchdog.HA_URL)", DECK_DIR],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "http://10.0.0.55:8123/")

        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append((req.full_url, req.get_method(), req.get_header("Authorization"), json.loads(req.data.decode()), timeout))
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        rf_watchdog.HA_URL = "http://192.168.137.1:8123///"
        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"}))
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertEqual(len(captured), 1)
        url, method, auth, payload, timeout = captured[0]
        self.assertEqual(url, "http://192.168.137.1:8123/api/states/sensor.rfdeck_link")
        self.assertEqual(method, "POST")
        self.assertEqual(auth, "Bearer test-secret-token")
        self.assertEqual(payload, {"state": "LIVE", "attributes": {"deck": "tb-x704v"}})
        self.assertEqual(timeout, rf_watchdog.HA_TIMEOUT)
        self.assertLessEqual(timeout, 3)

    def test_skips_cleanly_when_token_missing_or_ha_url_empty(self):
        with mock.patch("rf_watchdog.urllib.request.urlopen") as mock_urlopen:
            # Missing token file
            rf_watchdog.HA_TOKEN_FILE = os.path.join(self.tmpdir, "does_not_exist")
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)
            mock_urlopen.assert_not_called()

            # Empty/whitespace token file
            with open(self.token_path, "w", encoding="utf-8") as f:
                f.write("   \n")
            rf_watchdog.HA_TOKEN_FILE = self.token_path
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)
            mock_urlopen.assert_not_called()

            # Empty or slash-only HA_URL
            with open(self.token_path, "w", encoding="utf-8") as f:
                f.write("valid-token\n")
            for empty_url in ("", "   ", "///"):
                rf_watchdog.HA_URL = empty_url
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
            self.assertIsNone(rf_watchdog._ha_worker)
            mock_urlopen.assert_not_called()

    def test_persists_out_and_base_before_ha_push_and_delivery(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "OrderNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])

        events = []
        orig_replace = os.replace
        orig_ha_push = rf_watchdog.ha_push

        def tracked_replace(src, dst):
            res = orig_replace(src, dst)
            if dst == self.out_path:
                events.append("replace:OUT")
            elif dst == self.base_path:
                events.append("replace:BASE")
            return res

        def tracked_ha_push(entity, state, attrs):
            self.assertTrue(os.path.exists(self.out_path), "OUT must exist before ha_push")
            self.assertTrue(os.path.exists(self.base_path), "BASE must exist before ha_push")
            events.append(f"push:{entity}")
            return orig_ha_push(entity, state, attrs)

        def fake_urlopen(req, timeout=None):
            self.assertTrue(os.path.exists(self.out_path), "OUT must exist before HTTP delivery")
            self.assertTrue(os.path.exists(self.base_path), "BASE must exist before HTTP delivery")
            events.append(f"http:{req.full_url.rsplit('/', 1)[-1]}")
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace), \
             mock.patch("rf_watchdog.ha_push", side_effect=tracked_ha_push), \
             mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=fake_urlopen):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertTrue(wrote)
        self.assertGreaterEqual(len(events), 4)
        out_idx = events.index("replace:OUT")
        base_idx = events.index("replace:BASE")
        first_push_idx = min(i for i, e in enumerate(events) if e.startswith("push:"))
        self.assertLess(out_idx, first_push_idx)
        self.assertLess(base_idx, first_push_idx)
        self.assertIn("http:sensor.rfdeck_alert", events)
        self.assertIn("http:sensor.rfdeck_link", events)

    def test_run_cycle_non_blocking_when_ha_stalls(self):
        now_ts = time.time()
        self._insert_wifi([
            (f"aa:bb:cc:dd:ee:{i:02x}", f"BurstNet{i}", 1, 2412, -55, "WPA2", "Vendor", now_ts, now_ts)
            for i in range(10)
        ])

        started = threading.Event()
        release = threading.Event()

        def stalling_urlopen(req, timeout=None):
            started.set()
            release.wait(timeout=5.0)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        try:
            with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=stalling_urlopen):
                t0 = time.monotonic()
                base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
                elapsed = time.monotonic() - t0

                self.assertTrue(wrote)
                self.assertEqual(len(alerts), 10)
                self.assertLess(elapsed, 0.5, f"run_cycle blocked for {elapsed:.3f}s during HA stall")
                self.assertTrue(os.path.exists(self.out_path))
                self.assertTrue(os.path.exists(self.base_path))
                self.assertTrue(started.wait(timeout=2.0), "background HA worker did not start delivery")
        finally:
            release.set()
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)

    def test_bounded_queue_drops_overflow_without_blocking(self):
        rf_watchdog.HA_QUEUE_MAX = 3
        entered = threading.Event()
        release = threading.Event()

        def blocking_urlopen(req, timeout=None):
            entered.set()
            release.wait(timeout=5.0)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        try:
            with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=blocking_urlopen):
                self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": 0}))
                self.assertTrue(entered.wait(timeout=2.0))
                results = [
                    rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": i})
                    for i in range(1, 10)
                ]
                self.assertEqual(results[:3], [True, True, True])
                self.assertTrue(all(r is False for r in results[3:]))
        finally:
            release.set()
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)

    def test_consecutive_failure_cooldown_backoff_drops_and_recovers(self):
        rf_watchdog.HA_BACKOFF_BASE = 0.15
        rf_watchdog.HA_BACKOFF_MAX = 1.0
        calls = []

        def flaky_urlopen(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise OSError("network unreachable")
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=flaky_urlopen):
            for i in range(5):
                self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": i}))
            rf_watchdog._ha_queue.join()
            # First call fails and engages cooldown; remaining 4 in burst are dropped.
            self.assertEqual(len(calls), 1)
            self.assertEqual(rf_watchdog._ha_consec_fails, 1)

            # After cooldown expires, subsequent push attempts delivery and resets failure count.
            time.sleep(0.2)
            self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"}))
            rf_watchdog._ha_queue.join()
            self.assertEqual(len(calls), 2)
            self.assertEqual(rf_watchdog._ha_consec_fails, 0)
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

    def _fetch_outbox_rows(self):
        conn = sqlite3.connect(self.db_path)
        try:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ha_outbox'"
            ).fetchone()
            if not has_tbl:
                return []
            return conn.execute(
                "SELECT id, entity, state, attrs, created_ts, attempts, next_attempt_ts "
                "FROM ha_outbox ORDER BY id ASC"
            ).fetchall()
        finally:
            conn.close()

    def test_ha_ok_atomic_update_on_success_not_on_failure_and_emits_ha_ts(self):
        self.assertEqual(self._orig_attrs["HA_OK"], "/data/adb/edge-core/ha_ok")

        ha_ok = os.path.join(self.tmpdir, "nested", "ha_ok")
        rf_watchdog.HA_OK = ha_ok

        # Network error -> must NOT create ha_ok.
        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=OSError("down")):
            self.assertFalse(rf_watchdog._ha_deliver("sensor.rfdeck_link", "LIVE", {}))
        self.assertFalse(os.path.exists(ha_ok))

        # Reset cooldown and simulate non-2xx HTTP status -> must NOT create ha_ok.
        rf_watchdog._ha_consec_fails = 0
        rf_watchdog._ha_cooldown_until = 0.0
        bad_resp = mock.MagicMock()
        bad_resp.__enter__.return_value = bad_resp
        bad_resp.read.return_value = b"err"
        bad_resp.status = 502
        with mock.patch("rf_watchdog.urllib.request.urlopen", return_value=bad_resp):
            self.assertFalse(rf_watchdog._ha_deliver("sensor.rfdeck_link", "LIVE", {}))
        self.assertFalse(os.path.exists(ha_ok))

        # Reset cooldown and simulate HTTP 200 -> atomically creates ha_ok with non-null mtime (ha_ts).
        rf_watchdog._ha_consec_fails = 0
        rf_watchdog._ha_cooldown_until = 0.0
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.status = 200
        with mock.patch("rf_watchdog.urllib.request.urlopen", return_value=ok_resp):
            self.assertTrue(rf_watchdog._ha_deliver("sensor.rfdeck_alert", "NEW_BSSID", {"sev": "INFO"}))
        self.assertTrue(os.path.exists(ha_ok))
        ha_ts_1 = os.path.getmtime(ha_ok)
        self.assertIsNotNone(ha_ts_1)
        self.assertGreater(ha_ts_1, 0)
        # No leftover temp files in parent directory.
        leftovers = [n for n in os.listdir(os.path.dirname(ha_ok)) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_watchdog_state_json_contains_zero_pushed_keys(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "CleanNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.status = 200

        with mock.patch("rf_watchdog.urllib.request.urlopen", return_value=ok_resp):
            base, alerts, _ = rf_watchdog.run_cycle(
                {"bssids": {}, "ssid_bss": {}},
                [{"ts": "t0", "sev": "INFO", "rule": "LEGACY", "data": "old", "_pushed": 123.0}],
                dirty=False,
            )
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertTrue(all("_pushed" not in a for a in alerts))
        with open(self.out_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertGreaterEqual(len(persisted["alerts"]), 2)
        self.assertTrue(all("_pushed" not in a for a in persisted["alerts"]))

    def test_outbox_retries_after_failure_with_backoff_and_deletes_on_success(self):
        rf_watchdog.HA_BACKOFF_BASE = 0.08
        rf_watchdog.HA_BACKOFF_MAX = 0.5
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "RetryNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])

        delivered_alert = threading.Event()
        attempts_seen = []

        def flaky_urlopen(req, timeout=None):
            entity = req.full_url.rsplit("/", 1)[-1]
            payload = json.loads(req.data.decode())
            if entity == "sensor.rfdeck_alert":
                attempts_seen.append(payload)
                if len(attempts_seen) < 3:
                    raise OSError("HA offline")
                delivered_alert.set()
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            resp.status = 200
            return resp

        # Skip heartbeat on this cycle so only sensor.rfdeck_alert exercises outbox retry.
        rf_watchdog._hb = 1
        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=flaky_urlopen):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            self.assertTrue(delivered_alert.wait(timeout=3.0), "outbox alert was not retried and delivered")
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertEqual(len(attempts_seen), 3)
        self.assertEqual(attempts_seen[0]["state"], "NEW_BSSID")
        self.assertEqual(self._fetch_outbox_rows(), [])
        self.assertTrue(os.path.exists(rf_watchdog.HA_OK))

    def test_outbox_survives_worker_restart_and_delivers_when_ha_recovers(self):
        rf_watchdog.HA_BACKOFF_BASE = 0.05
        rf_watchdog.HA_BACKOFF_MAX = 0.2
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "OfflineNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
            ("aa:bb:cc:dd:ee:02", "OfflineNet", 6, 2437, -52, "WPA2", "Vendor", now_ts, now_ts),
        ])

        first_fail = threading.Event()

        def offline_urlopen(req, timeout=None):
            first_fail.set()
            raise OSError("network unreachable")

        # Skip heartbeat so only alerts are tested.
        rf_watchdog._hb = 1
        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=offline_urlopen):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            self.assertTrue(first_fail.wait(timeout=2.0))
            # Simulate daemon / worker restart while HA is still unreachable.
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)

        # Alerts must survive in ha_outbox in rf.db and ha_ok must not exist yet.
        pending = self._fetch_outbox_rows()
        self.assertGreaterEqual(len(pending), 3)  # 2x NEW_BSSID + 1x EVIL_TWIN
        pending_rules = [row[2] for row in pending]
        self.assertIn("EVIL_TWIN", pending_rules)
        self.assertTrue(any(row[5] >= 1 for row in pending), "expected attempt count >= 1 after failure")
        self.assertFalse(os.path.exists(rf_watchdog.HA_OK))

        # Wait past backoff, bring HA online, and restart worker.
        time.sleep(0.1)
        delivered = []

        def online_urlopen(req, timeout=None):
            entity = req.full_url.rsplit("/", 1)[-1]
            payload = json.loads(req.data.decode())
            delivered.append((entity, payload["state"], payload["attributes"]))
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            resp.status = 200
            return resp

        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=online_urlopen):
            self.assertTrue(rf_watchdog.wake_ha_worker())
            rf_watchdog.stop_ha_worker(timeout=3.0, drain=True)

        self.assertEqual(len(delivered), len(pending))
        self.assertIn("EVIL_TWIN", [d[1] for d in delivered])
        self.assertEqual(self._fetch_outbox_rows(), [])
        self.assertTrue(os.path.exists(rf_watchdog.HA_OK))

    def test_outbox_enforces_row_cap_max_age_and_keeps_heartbeats_ephemeral(self):
        rf_watchdog.HA_OUTBOX_MAX_ROWS = 5
        rf_watchdog.HA_OUTBOX_MAX_AGE_S = 60.0
        rf_watchdog.init_ha_outbox(self.db_path)

        now_ts = time.time()
        # Seed an expired row older than HA_OUTBOX_MAX_AGE_S.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO ha_outbox(entity, state, attrs, created_ts, attempts, next_attempt_ts) "
            "VALUES (?, ?, ?, ?, 0, 0.0)",
            ("sensor.rfdeck_alert", "EXPIRED_RULE", json.dumps({"sev": "INFO"}), now_ts - 120.0),
        )
        conn.commit()
        conn.close()

        # Generate a burst of 8 alerts while HA is offline (stub wake_ha_worker to inspect DB directly).
        self._insert_wifi([
            (f"aa:bb:cc:dd:ee:{i:02x}", f"CapNet{i}", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts)
            for i in range(8)
        ])
        with mock.patch.object(rf_watchdog, "wake_ha_worker", return_value=True), \
             mock.patch.object(rf_watchdog, "ha_push", return_value=True) as mock_hp:
            rf_watchdog._hb = 0  # Triggers sensor.rfdeck_link heartbeat on cycle 1
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

        # Heartbeat was dispatched ephemerally via ha_push, NOT stored in ha_outbox.
        mock_hp.assert_called_once()
        self.assertEqual(mock_hp.call_args[0][0], "sensor.rfdeck_link")

        rows = self._fetch_outbox_rows()
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r[1] == "sensor.rfdeck_alert" for r in rows))
        self.assertTrue(all(r[2] != "EXPIRED_RULE" for r in rows))
        # Newest 5 alerts (CapNet3..CapNet7) are retained.
        datas = [json.loads(r[3])["data"] for r in rows]
        for idx in range(3, 8):
            self.assertTrue(any(f"CapNet{idx}" in d for d in datas), f"expected CapNet{idx} in {datas}")


class TestRfWatchdogSchemaParity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_parity_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "wake_ha_worker": rf_watchdog.wake_ha_worker,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog.wake_ha_worker = lambda *args, **kwargs: False
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_all_six_alert_types(self, db_path, migrated):
        now_ts = time.time()
        if migrated:
            _init_watchdog_db(db_path)
        else:
            _init_legacy_watchdog_db(db_path)

        rf_watchdog.DB = db_path
        rf_watchdog.ALERT_T.clear()

        conn = sqlite3.connect(db_path)
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("aa:11:22:33:44:01", "WatchedNet", 1, 2412, -50, "WPA2", "V", now_ts - 4000, now_ts - 10),
                    ("aa:11:22:33:44:02", "CafeNet", 1, 2412, -48, "OPEN", "V", now_ts - 10, now_ts - 10),
                    ("aa:11:22:33:44:03", "CafeNet", 6, 2437, -49, "WPA2", "V", now_ts - 10, now_ts - 10),
                ],
            )
            conn.execute("INSERT INTO watch(key,ts) VALUES (?,?)", ("w:aa:11:22:33:44:01", now_ts - 5000))
            conn.commit()
        finally:
            conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 321, "tac": 456, "earfcn": 5230, "t": now_ts - 5}]}, f)
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump(
                {"pci": 321, "earfcn": 5230, "last": {"dl_bw": "n100", "phich": "one", "part_earfcn": 0}},
                f,
            )

        base = {
            "bssids": {"aa:11:22:33:44:01": {"ssid": "WatchedNet", "first": now_ts - 4000}},
            "ssid_bss": {"WatchedNet": {"aa:11:22:33:44:01": 2412}},
            "watch_state": {"w:aa:11:22:33:44:01": {"last": now_ts - 3600}},
            "mib": {"dl_bw": "n50", "phich": "one", "part_earfcn": 0},
        }
        rf_watchdog.run_cycle(base, [], dirty=False)

        conn = sqlite3.connect(db_path)
        try:
            has_node = rfdb_fleet.table_has_column(conn, "events", "node_id")
            self.assertEqual(has_node, migrated)
            if migrated:
                rows = conn.execute("SELECT kind, node_id FROM events").fetchall()
                kinds = {r[0] for r in rows}
                node_ids = {r[1] for r in rows}
                self.assertEqual(node_ids, {rfdb_fleet.get_local_node_id()})
            else:
                rows = conn.execute("SELECT kind FROM events").fetchall()
                kinds = {r[0] for r in rows}
            expected_kinds = {
                "WATCHLIST_SEEN",
                "NEW_BSSID",
                "EVIL_TWIN",
                "CIPHER_OPEN",
                "NEW_CELL",
                "CELL_RECONFIG",
            }
            self.assertTrue(expected_kinds.issubset(kinds), f"Missing event kinds: {expected_kinds - kinds}")
        finally:
            conn.close()

    def test_all_six_alert_types_persist_on_migrated_rf_collector_db(self):
        self._run_all_six_alert_types(os.path.join(self.tmpdir, "migrated.db"), migrated=True)

    def test_all_six_alert_types_persist_on_legacy_pre_migration_db(self):
        self._run_all_six_alert_types(os.path.join(self.tmpdir, "legacy.db"), migrated=False)


class TestRfWatchdogMultiNode(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_multinode_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_multinode_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "wake_ha_worker": rf_watchdog.wake_ha_worker,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog.wake_ha_worker = lambda *args, **kwargs: False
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
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def _fetch_events(self, kind=None):
        conn = sqlite3.connect(self.db_path)
        try:
            if kind is None:
                return conn.execute("SELECT ts, src, kind, data FROM events").fetchall()
            return conn.execute(
                "SELECT ts, src, kind, data FROM events WHERE kind = ?", (kind,)
            ).fetchall()
        finally:
            conn.close()

    def test_stale_peer_row_does_not_suppress_alerts_or_rewrite_watchdog_json(self):
        t0 = 1_700_000_000.0
        fresh_ts = t0 - 10.0
        stale_ts = t0 - 1000.0

        # tb-x704v (sorts before z-scout) has fresh rows at 2412 MHz;
        # z-scout (sorts after tb-x704v) has stale rows at 2437 MHz.
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CafeWiFi", 1, 2412, -48, "WPA2", "V", t0 - 5000, fresh_ts, "tb-x704v"),
            ("aa:00:00:00:00:01", "CafeWiFi", 6, 2437, -65, "WPA2", "V", t0 - 5000, stale_ts, "z-scout"),
            ("aa:00:00:00:00:02", "CafeWiFi", 1, 2412, -52, "WPA2", "V", t0 - 5000, fresh_ts, "tb-x704v"),
            ("aa:00:00:00:00:02", "CafeWiFi", 6, 2437, -70, "WPA2", "V", t0 - 5000, stale_ts, "z-scout"),
            ("de:ad:be:ef:00:01", "WatchedNet", 1, 2412, -55, "WPA2", "V", t0 - 5000, fresh_ts, "tb-x704v"),
            ("de:ad:be:ef:00:01", "WatchedNet", 6, 2437, -60, "WPA2", "V", t0 - 5000, stale_ts, "z-scout"),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:01", t0 - 5000))
        conn.commit()
        conn.close()

        base = {
            "bssids": {
                "aa:00:00:00:00:01": {"ssid": "CafeWiFi", "first": t0 - 5000},
                "aa:00:00:00:00:02": {"ssid": "CafeWiFi", "first": t0 - 5000},
                "de:ad:be:ef:00:01": {"ssid": "WatchedNet", "first": t0 - 5000},
            },
            "ssid_bss": {
                "CafeWiFi": {
                    "aa:00:00:00:00:01": 2412,
                    "aa:00:00:00:00:02": 2412,
                },
                "WatchedNet": {
                    "de:ad:be:ef:00:01": 2412,
                },
            },
            "watch_state": {
                "w:de:ad:be:ef:00:01": {"last": t0 - 2500.0},
            },
        }

        replaces = []
        executed_sql = []
        orig_replace = os.replace
        orig_connect = sqlite3.connect

        def tracked_replace(src, dst):
            replaces.append(dst)
            return orig_replace(src, dst)

        def tracing_connect(*args, **kwargs):
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(executed_sql.append)
            return c

        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace), \
             mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracing_connect):
            # Cycle 1: must emit EVIL_TWIN and WATCHLIST_SEEN, keep fresh mhz & watch_state.
            base, alerts, wrote1 = rf_watchdog.run_cycle(base, [], dirty=False)
            self.assertTrue(wrote1)
            self.assertIn(self.base_path, replaces)

            evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
            wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
            self.assertEqual(len(evil_alerts), 1)
            self.assertEqual(len(wl_alerts), 1)
            self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)
            self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 1)

            # Fresh timestamp and frequency must win over stale z-scout peer.
            self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], fresh_ts, places=3)
            self.assertEqual(base["ssid_bss"]["CafeWiFi"]["aa:00:00:00:00:01"], 2412)
            self.assertEqual(base["ssid_bss"]["CafeWiFi"]["aa:00:00:00:00:02"], 2412)
            self.assertEqual(base["ssid_bss"]["WatchedNet"]["de:ad:be:ef:00:01"], 2412)

            # Single bulk wifi query invariant (no per-key WHERE bssid queries).
            per_key_queries = [q for q in executed_sql if "WHERE bssid" in q or "where bssid" in q]
            self.assertEqual(per_key_queries, [])

            # Cycles 2 and 3 with unchanged multi-node rows: zero watchdog.json writes.
            for _ in range(2):
                replaces.clear()
                base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
                self.assertFalse(wrote)
                self.assertEqual(replaces, [self.out_path])
                self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], fresh_ts, places=3)
                self.assertEqual(base["ssid_bss"]["CafeWiFi"]["aa:00:00:00:00:01"], 2412)

    def test_multinode_null_last_alongside_fresh_and_null_only_bssid_preserved(self):
        t0 = 1_700_000_000.0
        fresh_ts = t0 - 5.0
        self._insert_wifi([
            # Fresh row + NULL last peer row -> fresh row must win
            ("aa:10:00:00:00:01", "DualNet", 1, 2412, -50, "WPA2", "V", t0 - 1000, fresh_ts, "a-node"),
            ("aa:10:00:00:00:01", "DualNet", 6, 2437, -40, "WPA2", "V", t0 - 1000, None, "z-node"),
            ("aa:10:00:00:00:02", "DualNet", 1, 2412, -52, "WPA2", "V", t0 - 1000, fresh_ts, "a-node"),
            # BSSID whose only row has last=None -> preserved in ssid_bss, no EVIL_TWIN
            ("bb:10:00:00:00:01", "NullOnlyNet", 1, 2412, -55, "WPA2", "V", t0 - 1000, None, "a-node"),
            ("bb:10:00:00:00:02", "NullOnlyNet", 1, 2412, -55, "WPA2", "V", t0 - 1000, fresh_ts, "a-node"),
        ])

        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

        self.assertTrue(wrote)
        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertIn("DualNet", evil_alerts[0]["key"])
        self.assertEqual(base["ssid_bss"]["DualNet"]["aa:10:00:00:00:01"], 2412)
        self.assertEqual(
            base["ssid_bss"]["NullOnlyNet"],
            {"bb:10:00:00:00:01": 2412, "bb:10:00:00:00:02": 2412},
        )

        # Unchanged next cycle must not rewrite watchdog.json.
        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote2 = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote2)

    def test_dedupe_wifi_rows_deterministic_tie_breaking_and_malformed_types(self):
        # Rows format: (bssid, ssid, mhz, rssi, cipher, last)
        rows = [
            # Higher numeric last wins over older numeric, None, bool, non-numeric, and NaN.
            ("03:00:00:00:00:01", "Net3", 2437, -30, "WPA2", 100.0),
            ("03:00:00:00:00:01", "Net3", 2412, -80, "WPA2", 200.0),
            ("03:00:00:00:00:01", "Net3", 2462, -20, "WPA2", None),
            ("03:00:00:00:00:01", "Net3", 2462, -20, "WPA2", True),
            ("03:00:00:00:00:01", "Net3", 2462, -20, "WPA2", "999999"),
            ("03:00:00:00:00:01", "Net3", 2462, -20, "WPA2", float("nan")),
            # Equal last -> highest numeric rssi wins (numeric beats None/bool/string/NaN).
            ("01:00:00:00:00:01", "Net1", 2412, -70, "WPA2", 500.0),
            ("01:00:00:00:00:01", "Net1", 2437, -45, "WPA2", 500.0),
            ("01:00:00:00:00:01", "Net1", 2462, None, "WPA2", 500.0),
            ("01:00:00:00:00:01", "Net1", 2462, True, "WPA2", 500.0),
            ("01:00:00:00:00:01", "Net1", 2462, "-10", "WPA2", 500.0),
            ("01:00:00:00:00:01", "Net1", 2462, float("nan"), "WPA2", 500.0),
            # Equal last & rssi -> non-null mhz, then non-null ssid, then non-null cipher.
            ("02:00:00:00:00:01", "Net2", None, -50, "WPA2", 500.0),
            ("02:00:00:00:00:01", None, 2412, -50, "WPA2", 500.0),
            ("02:00:00:00:00:01", "Net2", 2412, -50, None, 500.0),
            ("02:00:00:00:00:01", "Net2", 2412, -50, "WPA2", 500.0),
            # Only last=None row -> still preserved.
            ("04:00:00:00:00:01", "NullOnly", 2412, -60, "OPEN", None),
            # Numeric last=0.0 still beats None/bool.
            ("05:00:00:00:00:01", "ZeroLast", 2412, -60, "WPA2", None),
            ("05:00:00:00:00:01", "ZeroLast", 2412, -60, "WPA2", True),
            ("05:00:00:00:00:01", "ZeroLast", 2412, -60, "WPA2", 0.0),
        ]

        deduped_fwd = rf_watchdog._dedupe_wifi_rows(rows)
        deduped_rev = rf_watchdog._dedupe_wifi_rows(list(reversed(rows)))

        expected = [
            ("01:00:00:00:00:01", "Net1", 2437, -45, "WPA2", 500.0),
            ("02:00:00:00:00:01", "Net2", 2412, -50, "WPA2", 500.0),
            ("03:00:00:00:00:01", "Net3", 2412, -80, "WPA2", 200.0),
            ("04:00:00:00:00:01", "NullOnly", 2412, -60, "OPEN", None),
            ("05:00:00:00:00:01", "ZeroLast", 2412, -60, "WPA2", 0.0),
        ]
        self.assertEqual(deduped_fwd, expected)
        self.assertEqual(deduped_rev, expected)


class TestRfWatchdogDurabilityAndQuarantine(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_durability_test_")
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
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)
        self._orig_pending_alerts = list(rf_watchdog._PENDING_ALERTS)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._PENDING_ALERTS.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._PENDING_ALERTS[:] = self._orig_pending_alerts
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_run_cycle_fsyncs_out_base_and_wd_reset_unlink_parent_dir(self):
        import stat

        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "SyncNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(now_ts))

        events = []
        orig_fsync = os.fsync
        orig_replace = os.replace
        orig_unlink = os.unlink

        def tracked_fsync(fd):
            st = os.fstat(fd)
            events.append("fsync:dir" if stat.S_ISDIR(st.st_mode) else "fsync:file")
            return orig_fsync(fd)

        def tracked_replace(src, dst):
            events.append(("replace", dst))
            return orig_replace(src, dst)

        def tracked_unlink(path):
            events.append(("unlink", path))
            return orig_unlink(path)

        with mock.patch("rf_watchdog.os.fsync", side_effect=tracked_fsync), \
             mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace), \
             mock.patch("rf_watchdog.os.unlink", side_effect=tracked_unlink):
            _, _, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

        self.assertTrue(wrote)
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertEqual(
            events,
            [
                "fsync:file",
                ("replace", self.out_path),
                "fsync:dir",
                "fsync:file",
                ("replace", self.base_path),
                "fsync:dir",
                ("unlink", self.wd_reset_path),
                "fsync:dir",
            ],
        )
        leftovers = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_load_base_missing_file_is_quiet_with_no_alert(self):
        import io

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertEqual(rf_watchdog._PENDING_ALERTS, [])
        corrupt_files = [f for f in os.listdir(self.tmpdir) if ".corrupt." in f]
        self.assertEqual(corrupt_files, [])

    def test_load_base_corrupt_json_quarantines_and_alerts_through_main(self):
        import io
        import stat

        raw_corrupt = "{not valid json"
        with open(self.base_path, "w", encoding="utf-8") as f:
            f.write(raw_corrupt)

        fsync_kinds = []
        orig_fsync = os.fsync

        def tracked_fsync(fd):
            st = os.fstat(fd)
            fsync_kinds.append("dir" if stat.S_ISDIR(st.st_mode) else "file")
            return orig_fsync(fd)

        pushed = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushed.append((entity, state, attrs))

        class StopLoop(Exception):
            pass

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf), \
             mock.patch("rf_watchdog.os.fsync", side_effect=tracked_fsync), \
             mock.patch("rf_watchdog.time.sleep", side_effect=StopLoop()):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        corrupt_files = [f for f in os.listdir(self.tmpdir) if f.startswith("watchdog.json.corrupt.")]
        self.assertEqual(len(corrupt_files), 1)
        backup_path = os.path.join(self.tmpdir, corrupt_files[0])
        with open(backup_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), raw_corrupt)
        self.assertIn("dir", fsync_kinds)
        self.assertIn(backup_path, stderr_buf.getvalue())
        self.assertEqual(rf_watchdog._PENDING_ALERTS, [])

        with open(self.out_path, "r", encoding="utf-8") as f:
            out_data = json.load(f)
        corrupt_alerts = [a for a in out_data["alerts"] if a.get("rule") == "BASELINE_CORRUPT"]
        self.assertEqual(len(corrupt_alerts), 1)
        self.assertEqual(corrupt_alerts[0]["sev"], "HIGH")
        self.assertIn(backup_path, corrupt_alerts[0]["data"])

        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert" and p[1] == "BASELINE_CORRUPT"]
        self.assertEqual(len(alert_pushes), 1)
        self.assertEqual(alert_pushes[0][2]["sev"], "HIGH")
        self.assertIn(backup_path, alert_pushes[0][2]["data"])

    def test_load_base_invalid_utf8_and_non_dict_root_quarantines(self):
        import io

        # Invalid UTF-8
        with open(self.base_path, "wb") as f:
            f.write(b"\xff\xfe\x00invalid")
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertEqual(len(rf_watchdog._PENDING_ALERTS), 1)
        self.assertEqual(rf_watchdog._PENDING_ALERTS[0]["rule"], "BASELINE_CORRUPT")
        self.assertEqual(rf_watchdog._PENDING_ALERTS[0]["sev"], "HIGH")
        self.assertIn("UnicodeDecodeError", stderr_buf.getvalue())
        rf_watchdog._PENDING_ALERTS.clear()

        # Non-dict JSON root
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(["not", "a", "dict"], f)
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertEqual(len(rf_watchdog._PENDING_ALERTS), 1)
        self.assertEqual(rf_watchdog._PENDING_ALERTS[0]["rule"], "BASELINE_CORRUPT")
        self.assertIn("expected JSON object", stderr_buf.getvalue())
        corrupt_files = [f for f in os.listdir(self.tmpdir) if f.startswith("watchdog.json.corrupt.")]
        self.assertEqual(len(corrupt_files), 2)

    def test_load_base_quarantine_rename_failure_still_logs_and_alerts(self):
        import errno
        import io

        with open(self.base_path, "w", encoding="utf-8") as f:
            f.write("{broken")

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf), \
             mock.patch("rf_watchdog.os.replace", side_effect=OSError(errno.EROFS, "read-only fs")):
            base, dirty = rf_watchdog.load_base(self.base_path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertIn("failed", stderr_buf.getvalue())
        self.assertEqual(len(rf_watchdog._PENDING_ALERTS), 1)
        self.assertEqual(rf_watchdog._PENDING_ALERTS[0]["rule"], "BASELINE_CORRUPT")
        self.assertEqual(rf_watchdog._PENDING_ALERTS[0]["sev"], "HIGH")

    def test_load_base_propagates_transient_os_error(self):
        import errno
        import io

        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump({"bssids": {}, "ssid_bss": {}}, f)

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf), \
             mock.patch("builtins.open", side_effect=OSError(errno.EIO, "disk read error")):
            with self.assertRaises(OSError) as ctx:
                rf_watchdog.load_base(self.base_path)

        self.assertEqual(ctx.exception.errno, errno.EIO)
        self.assertIn("failed to read baseline", stderr_buf.getvalue())
        self.assertEqual(rf_watchdog._PENDING_ALERTS, [])


if __name__ == "__main__":
    unittest.main()
