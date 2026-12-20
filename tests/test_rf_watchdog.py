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
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


def _init_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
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
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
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
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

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

        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["key"], "WATCH:" + watched_key)
        self.assertEqual(wl_alerts[0]["data"], watched_key + " back after 45m offline")
        self.assertNotIn("msg", wl_alerts[0])

        # Verify HA push received populated data and key attributes for WATCHLIST_SEEN.
        wl_pushes = [p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_pushes), 1)
        _, _, attrs = wl_pushes[0]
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

        with mock.patch("rf_watchdog.time.time", return_value=t1):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertAlmostEqual(base["watch_state"][watched_key]["last"], t1 - 5, places=3)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len([p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 1)

        # After the 900s cooldown expires, a new reappearance fires both alert and DB event.
        t2 = t0 + 901.0
        self._insert_wifi([
            (watched_bssid, "TargetNet", 1, 2412, -58, "WPA2", "V", t0 - 5000, t2 - 5),
        ])
        base["watch_state"][watched_key] = {"last": (t2 - 5) - 2820}  # 47m offline

        with mock.patch("rf_watchdog.time.time", return_value=t2):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        wl_alerts_after = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts_after), 2)
        self.assertEqual(wl_alerts_after[-1]["data"], watched_key + " back after 47m offline")
        self.assertEqual(wl_alerts_after[-1]["key"], "WATCH:" + watched_key)
        self.assertEqual(len([p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]), 2)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 2)

    def test_lte_watchlist_reappearance_alert_ha_push_and_cooldown(self):
        t0 = 1_700_000_000.0
        watched_key = "c:202"

        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", (watched_key, t0 - 5000))
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 202, "tac": 100, "earfcn": 1950, "t": t0 - 10}]}, f)

        pushes = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushes.append((entity, state, attrs))

        base = {
            "bssids": {},
            "ssid_bss": {},
            "cells": {"202:100": t0 - 5000},
            # 45m offline gap: (t0 - 10) - (t0 - 2710) == 2700s (45m)
            "watch_state": {
                watched_key: {"last": t0 - 2710},
            },
        }

        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["sev"], "HIGH")
        self.assertEqual(wl_alerts[0]["key"], "WATCH:c:202")
        self.assertEqual(wl_alerts[0]["data"], "c:202 back after 45m offline")
        self.assertAlmostEqual(base["watch_state"][watched_key]["last"], t0 - 10, places=3)

        wl_pushes = [p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_pushes), 1)
        _, _, attrs = wl_pushes[0]
        self.assertEqual(attrs["sev"], "HIGH")
        self.assertEqual(attrs["key"], "WATCH:c:202")
        self.assertEqual(attrs["data"], "c:202 back after 45m offline")

        wl_events = self._fetch_events("WATCHLIST_SEEN")
        self.assertEqual(len(wl_events), 1)
        self.assertEqual(wl_events[0][1], "watch")
        self.assertEqual(wl_events[0][2], "WATCHLIST_SEEN")
        self.assertEqual(wl_events[0][3], watched_key)

        # Unchanged cycle must not mark baseline dirty.
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

        # Within 900s cooldown, another reappearance updates watch_state but suppresses alert/event/push.
        t1 = t0 + 60.0
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 202, "tac": 100, "earfcn": 1950, "t": t1 - 5}]}, f)
        base["watch_state"][watched_key] = {"last": (t1 - 5) - 2760}

        with mock.patch("rf_watchdog.time.time", return_value=t1):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertAlmostEqual(base["watch_state"][watched_key]["last"], t1 - 5, places=3)
        self.assertEqual(len([a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len([p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]), 1)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 1)

        # After 900s cooldown expires, a new reappearance fires alert, event, and HA push.
        t2 = t0 + 901.0
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 202, "tac": 100, "earfcn": 1950, "t": t2 - 5}]}, f)
        base["watch_state"][watched_key] = {"last": (t2 - 5) - 2820}

        with mock.patch("rf_watchdog.time.time", return_value=t2):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        wl_alerts_after = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts_after), 2)
        self.assertEqual(wl_alerts_after[-1]["data"], "c:202 back after 47m offline")
        self.assertEqual(len([p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]), 2)
        self.assertEqual(len(self._fetch_events("WATCHLIST_SEEN")), 2)

    def test_lte_watchlist_duplicate_pci_timestamps_placeholder_and_unwatch_cleanup(self):
        t0 = 1_700_000_000.0
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:202", t0 - 5000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:?", t0 - 5000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:999", t0 - 5000))
        conn.commit()
        conn.close()

        # Multiple entries for PCI 202 with invalid and older timestamps alongside the newest valid timestamp,
        # plus placeholder "?" and null PCI entries.
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({
                "cells": [
                    {"pci": 202, "tac": 100, "earfcn": 1950, "t": t0 - 120},
                    {"pci": 202, "tac": 100, "earfcn": 1950, "t": "not-a-number"},
                    {"pci": 202, "tac": 100, "earfcn": 1950, "t": None},
                    {"pci": 202, "tac": 100, "earfcn": 1950, "t": True},
                    {"pci": 202, "tac": 100, "earfcn": 1950},
                    {"pci": 202, "tac": 100, "earfcn": 5230, "t": t0 - 15},
                    {"pci": "?", "tac": 100, "earfcn": 1950, "t": t0 - 5},
                    {"pci": None, "tac": 100, "earfcn": 1950, "t": t0 - 5},
                    "not-a-dict",
                ]
            }, f)

        base = {
            "bssids": {},
            "ssid_bss": {},
            "cells": {"202:100": t0 - 5000, "?:100": t0 - 5000},
            "watch_state": {
                "c:202": {"last": t0 - 2715},
                "c:999": {"last": t0 - 4000},
                "c:stale": {"last": t0 - 6000},
            },
        }

        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        # Newest valid numeric "t" (t0 - 15) must win for PCI 202.
        self.assertAlmostEqual(base["watch_state"]["c:202"]["last"], t0 - 15, places=3)
        # Placeholder c:? must be ignored and never added to watch_state or alerted.
        self.assertNotIn("c:?", base["watch_state"])
        # Still-watched c:999 must be retained even when absent from lte_state.json.
        self.assertIn("c:999", base["watch_state"])
        # Unwatched c:stale must be removed.
        self.assertNotIn("c:stale", base["watch_state"])

        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["key"], "WATCH:c:202")
        self.assertEqual(wl_alerts[0]["data"], "c:202 back after 45m offline")

        # Unwatching c:202 must remove it from base["watch_state"] and mark baseline dirty.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM watch WHERE key = ?", ("c:202",))
        conn.commit()
        conn.close()

        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        self.assertNotIn("c:202", base["watch_state"])
        self.assertIn("c:999", base["watch_state"])
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertNotIn("c:202", persisted["watch_state"])

    def test_normalize_base_repairs_malformed_watch_state(self):
        # Non-dict watch_state is reset to {} and marked dirty.
        for bad_ws in (None, "corrupt", ["c:202"], 123):
            base, dirty = rf_watchdog.normalize_base(
                {"bssids": {}, "ssid_bss": {}, "watch_state": bad_ws}
            )
            self.assertTrue(dirty)
            self.assertEqual(base["watch_state"], {})

        # Malformed per-key entries are pruned while valid entries are preserved.
        corrupt_doc = {
            "bssids": {},
            "ssid_bss": {},
            "watch_state": {
                "c:202": {"last": 1_700_000_000.0},
                "w:aa:bb:cc:dd:ee:01": {"last": 1_700_000_010},
                "w:bad:none": None,
                "c:bad:str": "not-a-dict",
                "c:bad:empty": {},
                "c:bad:non_numeric": {"last": "12345"},
                "c:bad:bool": {"last": True},
                "": {"last": 1_700_000_000.0},
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(corrupt_doc, f)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertEqual(
            base["watch_state"],
            {
                "c:202": {"last": 1_700_000_000.0},
                "w:aa:bb:cc:dd:ee:01": {"last": 1_700_000_010},
            },
        )

        # Persisting and reloading the repaired baseline reports dirty=False.
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        _, dirty_after = rf_watchdog.load_base(self.base_path)
        self.assertFalse(dirty_after)

    def test_watchlist_malformed_watch_state_logs_stderr_and_continues(self):
        import io

        t0 = 1_700_000_000.0
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "Net1", 1, 2412, -55, "WPA2", "V", t0 - 5000, t0 - 10),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:01", t0 - 5000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:202", t0 - 5000))
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 202, "tac": 100, "earfcn": 1950, "t": t0 - 10}]}, f)

        # Pass malformed watch_state directly to run_cycle() (bypassing load_base) to verify runtime isolation.
        base = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Net1", "first": t0 - 5000}},
            "ssid_bss": {"Net1": {"aa:bb:cc:dd:ee:01": 2412}},
            "cells": {"202:100": t0 - 5000},
            "watch_state": {
                "w:aa:bb:cc:dd:ee:01": None,
                "c:202": {"last": t0 - 2710},
                "w:stale:key": {"last": t0 - 5000},
            },
        }

        stderr_buf = io.StringIO()
        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("sys.stderr", stderr_buf):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        self.assertIn("w:aa:bb:cc:dd:ee:01", stderr_buf.getvalue())
        # Remaining watched key c:202 still fires WATCHLIST_SEEN.
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["key"], "WATCH:c:202")
        # Stale key cleanup still ran and corrupt entry was repaired with current last_seen.
        self.assertNotIn("w:stale:key", base["watch_state"])
        self.assertEqual(base["watch_state"]["w:aa:bb:cc:dd:ee:01"], {"last": t0 - 10})
        self.assertEqual(base["watch_state"]["c:202"], {"last": t0 - 10})

        # Non-dict watch_state at runtime also logs to stderr and resets cleanly.
        base_bad_ws = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Net1", "first": t0 - 5000}},
            "ssid_bss": {"Net1": {"aa:bb:cc:dd:ee:01": 2412}},
            "cells": {"202:100": t0 - 5000},
            "watch_state": "corrupt-not-a-dict",
        }
        stderr_buf2 = io.StringIO()
        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("sys.stderr", stderr_buf2):
            base_bad_ws, _, wrote2 = rf_watchdog.run_cycle(base_bad_ws, [], dirty=False)

        self.assertTrue(wrote2)
        self.assertIn("watch_state", stderr_buf2.getvalue())
        self.assertIsInstance(base_bad_ws["watch_state"], dict)
        self.assertEqual(base_bad_ws["watch_state"]["c:202"], {"last": t0 - 10})

    def test_watchlist_sqlite_operational_error_propagates_and_logs_in_main(self):
        import io

        t0 = 1_700_000_000.0
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:202", t0 - 5000))
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 202, "tac": 100, "earfcn": 1950, "t": t0 - 10}]}, f)

        base = {
            "bssids": {},
            "ssid_bss": {},
            "cells": {"202:100": t0 - 5000},
            "watch_state": {"c:202": {"last": t0 - 2710}},
        }

        orig_connect = sqlite3.connect

        def make_failing_conn(fail_predicate, closed_counter):
            class FailingWatchConn:
                def __init__(self, real_conn):
                    self._conn = real_conn

                def execute(self, sql, params=()):
                    if fail_predicate(sql, params):
                        raise sqlite3.OperationalError("database is locked")
                    return self._conn.execute(sql, params)

                def commit(self):
                    return self._conn.commit()

                def close(self):
                    closed_counter["count"] += 1
                    return self._conn.close()

            return lambda *a, **kw: FailingWatchConn(orig_connect(*a, **kw))

        # 1. OperationalError on SELECT key FROM watch propagates and closes connection.
        closed_select = {"count": 0}
        with mock.patch(
            "rf_watchdog.sqlite3.connect",
            side_effect=make_failing_conn(lambda sql, params: "FROM watch" in sql, closed_select),
        ), mock.patch("rf_watchdog.time.time", return_value=t0):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(dict(base), [], dirty=False)
        self.assertEqual(closed_select["count"], 1)

        # 2. OperationalError on INSERT INTO events for WATCHLIST_SEEN propagates and closes connection.
        closed_insert = {"count": 0}
        with mock.patch(
            "rf_watchdog.sqlite3.connect",
            side_effect=make_failing_conn(lambda sql, params: "WATCHLIST_SEEN" in params, closed_insert),
        ), mock.patch("rf_watchdog.time.time", return_value=t0):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(dict(base), [], dirty=False)
        self.assertEqual(closed_insert["count"], 1)

        # 3. End-to-end through main(): OperationalError in watchlist SELECT logs to sys.stderr.
        rf_watchdog.ALERT_T.clear()

        class StopLoop(Exception):
            pass

        stderr_buf = io.StringIO()
        closed_main = {"count": 0}
        with mock.patch("rf_watchdog.load_base", return_value=(dict(base), False)), \
             mock.patch(
                 "rf_watchdog.sqlite3.connect",
                 side_effect=make_failing_conn(lambda sql, params: "FROM watch" in sql, closed_main),
             ), \
             mock.patch("rf_watchdog.time.sleep", side_effect=StopLoop()), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(closed_main["count"], 1)
        self.assertIn("database is locked", stderr_buf.getvalue())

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
        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.CYCLE, rf_watchdog.CYCLE])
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
        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.CYCLE])
        self.assertIn("database is locked", stderr_buf2.getvalue())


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
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "HA_URL": rf_watchdog.HA_URL,
            "HA_TOKEN_FILE": rf_watchdog.HA_TOKEN_FILE,
            "HA_TIMEOUT": rf_watchdog.HA_TIMEOUT,
            "HA_QUEUE_MAX": rf_watchdog.HA_QUEUE_MAX,
            "HA_BACKOFF_BASE": rf_watchdog.HA_BACKOFF_BASE,
            "HA_BACKOFF_MAX": rf_watchdog.HA_BACKOFF_MAX,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.HA_TOKEN_FILE = self.token_path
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
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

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


if __name__ == "__main__":
    unittest.main()
