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
            "_last_prune_mono": rf_watchdog._last_prune_mono,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)
        self._orig_persisted_watch_last = dict(rf_watchdog._persisted_watch_last)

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
        rf_watchdog._last_prune_mono = None
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._persisted_watch_last.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._persisted_watch_last.clear()
        rf_watchdog._persisted_watch_last.update(self._orig_persisted_watch_last)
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

        m0 = 100.0
        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m0):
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

        m1 = m0 + 60.0
        with mock.patch("rf_watchdog.time.time", return_value=t1), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m1):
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

        m2 = m0 + 901.0
        with mock.patch("rf_watchdog.time.time", return_value=t2), \
             mock.patch("rf_watchdog.time.monotonic", return_value=m2):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertTrue(wrote)
        wl_alerts_after = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts_after), 2)
        self.assertEqual(wl_alerts_after[-1]["data"], watched_key + " back after 47m offline")
        self.assertEqual(wl_alerts_after[-1]["key"], "WATCH:" + watched_key)
        self.assertEqual(len([p for p in pushes if p[0] == "sensor.rfdeck_alert" and p[1] == "WATCHLIST_SEEN"]), 2)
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

        # Mixed valid and invalid alert items -> filters invalid, marks missing _pushed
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
        self.assertIn("_pushed", hydrated[0])
        self.assertEqual(hydrated[1]["rule"], "NEW_BSSID")
        self.assertEqual(hydrated[1]["_pushed"], 1234.5)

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
        self.assertEqual(len([p for p in pushed if p[0] == "sensor.rfdeck_alert" and p[1] == "EVIL_TWIN"]), 1)

        # Simulate daemon restart: reset in-memory ALERT_T and _hb, reload BASE and OUT.
        pushed.clear()
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._hb = 0
        restarted_base, restarted_dirty = rf_watchdog.load_base(self.base_path)
        restarted_alerts = rf_watchdog.load_alerts(self.out_path)
        self.assertEqual(len(restarted_alerts), len(alerts))

        # First cycle after restart: preserves prior alerts, emits no duplicate EVIL_TWIN, zero alert ha_push.
        restarted_base, restarted_alerts, _ = rf_watchdog.run_cycle(
            restarted_base, restarted_alerts, dirty=restarted_dirty
        )
        evil_alerts = [a for a in restarted_alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)
        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert"]
        self.assertEqual(alert_pushes, [])

        with open(self.out_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(len([a for a in persisted["alerts"] if a.get("rule") == "EVIL_TWIN"]), 1)
        self.assertEqual(len(persisted["alerts"]), len(alerts))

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

        # Caller inputs, module globals, disk files, DB events, and HA pushes must be untouched.
        self.assertEqual(base, base_before)
        self.assertEqual(alerts, alerts_before)
        self.assertEqual(rf_watchdog.ALERT_T, alert_t_before)
        self.assertEqual(rf_watchdog._hb, 5)
        self.assertEqual(pushed, [])
        self.assertEqual(self._fetch_events(), [])
        self.assertFalse(os.path.exists(self.out_path))
        with open(self.base_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), base_before)

        # Next healthy cycle must re-evaluate and commit all 6 event types and update watchdog.json.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(rf_watchdog._hb, 6)
        self.assertTrue(len(pushed) > 0)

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

    def test_baseline_eviction_for_bssids_ssid_bss_cipher_evt_and_cells(self):
        t0 = 1_750_000_000.0
        cur_day = int(t0 // 86400)
        old_bssid_ts = t0 - rf_watchdog.BSSID_RETENTION_S - 60.0
        recent_bssid_ts = t0 - (rf_watchdog.BSSID_RETENTION_S / 2.0)
        old_cell_ts = t0 - rf_watchdog.CELL_RETENTION_S - 60.0
        recent_cell_ts = t0 - (rf_watchdog.CELL_RETENTION_S / 2.0)

        # Active Wi-Fi rows: keep_long (first >30d ago, still in wifi_last) and fresh_ap.
        self._insert_wifi([
            ("aa:00:00:00:00:01", "SharedNet", 1, 2412, -50, "WPA2", "V", old_bssid_ts, t0 - 10),
            ("aa:00:00:00:00:02", "FreshNet", 6, 2437, -55, "OPEN", "V", t0 - 100, t0 - 5),
        ])
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 10, "tac": 20, "earfcn": 1950, "t": old_cell_ts}]}, f)

        base = {
            "bssids": {
                "aa:00:00:00:00:01": {"ssid": "SharedNet", "first": old_bssid_ts},
                "aa:00:00:00:00:02": {"ssid": "FreshNet", "first": t0 - 100},
                "bb:00:00:00:00:01": {"ssid": "SharedNet", "first": old_bssid_ts},  # absent & expired -> evict
                "bb:00:00:00:00:02": {"ssid": "GoneNet", "first": old_bssid_ts},    # absent & expired -> evict + drop SSID
                "cc:00:00:00:00:01": {"ssid": "RecentGone", "first": recent_bssid_ts},  # absent but <30d -> keep
            },
            "ssid_bss": {
                "SharedNet": {
                    "aa:00:00:00:00:01": 2412,
                    "bb:00:00:00:00:01": 2462,
                },
                "GoneNet": {"bb:00:00:00:00:02": 5180},
                "RecentGone": {"cc:00:00:00:00:01": 2437},
                "FreshNet": {"aa:00:00:00:00:02": 2437},
                "EmptyStaleNet": {},
            },
            "cipher_evt": {
                "aa:00:00:00:00:02|OPEN": cur_day,
                "bb:00:00:00:00:01|OPEN": cur_day - 1,
                "bb:00:00:00:00:02|WPA-PSK": cur_day - 5,
            },
            "cells": {
                "10:20": old_cell_ts,       # currently active -> keep
                "30:40": old_cell_ts,       # inactive & >7d -> evict
                "50:60": recent_cell_ts,    # inactive & <7d -> keep
            },
        }

        with mock.patch("rf_watchdog.time.time", return_value=t0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=500.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        self.assertIn("aa:00:00:00:00:01", base["bssids"])
        self.assertIn("aa:00:00:00:00:02", base["bssids"])
        self.assertIn("cc:00:00:00:00:01", base["bssids"])
        self.assertNotIn("bb:00:00:00:00:01", base["bssids"])
        self.assertNotIn("bb:00:00:00:00:02", base["bssids"])

        self.assertEqual(base["ssid_bss"]["SharedNet"], {"aa:00:00:00:00:01": 2412})
        self.assertNotIn("GoneNet", base["ssid_bss"])
        self.assertNotIn("EmptyStaleNet", base["ssid_bss"])
        self.assertEqual(base["ssid_bss"]["RecentGone"], {"cc:00:00:00:00:01": 2437})

        self.assertEqual(base["cipher_evt"], {"aa:00:00:00:00:02|OPEN": cur_day})
        self.assertIn("10:20", base["cells"])
        self.assertIn("50:60", base["cells"])
        self.assertNotIn("30:40", base["cells"])

        # Subsequent cycle within PRUNE_INTERVAL_S should not prune again.
        base["cipher_evt"]["stale|OPEN"] = cur_day - 2
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=510.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertIn("stale|OPEN", base["cipher_evt"])

        # After PRUNE_INTERVAL_S elapses, periodic pruning runs again.
        with mock.patch("rf_watchdog.time.time", return_value=t0 + rf_watchdog.PRUNE_INTERVAL_S), \
             mock.patch("rf_watchdog.time.monotonic", return_value=500.0 + rf_watchdog.PRUNE_INTERVAL_S):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertNotIn("stale|OPEN", base["cipher_evt"])

    def test_pruning_skipped_when_wifi_empty_or_clock_unsynced(self):
        t_synced = 1_750_000_000.0
        old_ts = t_synced - rf_watchdog.BSSID_RETENTION_S - 120.0
        base = {
            "bssids": {"bb:00:00:00:00:99": {"ssid": "OldNet", "first": old_ts}},
            "ssid_bss": {"OldNet": {"bb:00:00:00:00:99": 2412}},
            "cipher_evt": {"bb:00:00:00:00:99|OPEN": int(t_synced // 86400) - 2},
            "cells": {"99:99": old_ts},
        }

        # 1) Empty wifi table with synced clock -> skip pruning.
        with mock.patch("rf_watchdog.time.time", return_value=t_synced), \
             mock.patch("rf_watchdog.time.monotonic", return_value=100.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertFalse(wrote)
        self.assertIn("bb:00:00:00:00:99", base["bssids"])
        self.assertIn("OldNet", base["ssid_bss"])
        self.assertIn("99:99", base["cells"])

        # 2) Non-empty wifi table with unsynced RTC (epoch 1970) -> skip pruning.
        t_unsynced = 500_000.0
        self._insert_wifi([
            ("aa:00:00:00:00:01", "LiveNet", 1, 2412, -50, "WPA2", "V", t_unsynced, t_unsynced),
        ])
        base["bssids"]["aa:00:00:00:00:01"] = {"ssid": "LiveNet", "first": t_unsynced}
        base["ssid_bss"]["LiveNet"] = {"aa:00:00:00:00:01": 2412}
        with mock.patch("rf_watchdog.time.time", return_value=t_unsynced), \
             mock.patch("rf_watchdog.time.monotonic", return_value=200.0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertIn("bb:00:00:00:00:99", base["bssids"])
        self.assertIn("OldNet", base["ssid_bss"])

    def test_watch_state_flushes_are_throttled_during_steady_visibility(self):
        t0 = 1_750_000_000.0
        watched_bssid = "de:ad:be:ef:11:22"
        watched_key = "w:" + watched_bssid
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", (watched_key, t0 - 1000))
        conn.commit()
        conn.close()

        self._insert_wifi([
            (watched_bssid, "SteadyNet", 1, 2412, -50, "WPA2", "V", t0 - 1000, t0),
        ])
        base = {
            "bssids": {watched_bssid: {"ssid": "SteadyNet", "first": t0 - 1000}},
            "ssid_bss": {"SteadyNet": {watched_bssid: 2412}},
            "watch_state": {watched_key: {"last": t0}},
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        base, _ = rf_watchdog.load_base(self.base_path)

        replaces = []
        orig_replace = os.replace

        def tracked_replace(src, dst):
            replaces.append(dst)
            return orig_replace(src, dst)

        alerts = []
        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace):
            # 5 steady cycles advancing wifi.last by 10s each -> 0 watchdog.json writes, exact in-memory tracking.
            for step in range(1, 6):
                t_step = t0 + step * 10.0
                self._insert_wifi([
                    (watched_bssid, "SteadyNet", 1, 2412, -50, "WPA2", "V", t0 - 1000, t_step),
                ])
                with mock.patch("rf_watchdog.time.time", return_value=t_step), \
                     mock.patch("rf_watchdog.time.monotonic", return_value=100.0 + step * 10.0):
                    base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
                self.assertFalse(wrote)
                self.assertAlmostEqual(base["watch_state"][watched_key]["last"], t_step, places=3)
            self.assertEqual([p for p in replaces if p == self.base_path], [])

            # Once last advances >= WATCH_STATE_FLUSH_S (300s), watchdog.json is flushed.
            t_flush = t0 + rf_watchdog.WATCH_STATE_FLUSH_S
            self._insert_wifi([
                (watched_bssid, "SteadyNet", 1, 2412, -50, "WPA2", "V", t0 - 1000, t_flush),
            ])
            with mock.patch("rf_watchdog.time.time", return_value=t_flush), \
                 mock.patch("rf_watchdog.time.monotonic", return_value=100.0 + rf_watchdog.WATCH_STATE_FLUSH_S):
                base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertEqual([p for p in replaces if p == self.base_path], [self.base_path])
            with open(self.base_path, "r", encoding="utf-8") as f:
                persisted = json.load(f)
            self.assertAlmostEqual(persisted["watch_state"][watched_key]["last"], t_flush, places=3)

        # If os.replace(tmp, BASE) fails on a flush, _persisted_watch_last must NOT advance.
        t_fail = t_flush + rf_watchdog.WATCH_STATE_FLUSH_S
        self._insert_wifi([
            (watched_bssid, "SteadyNet", 1, 2412, -50, "WPA2", "V", t0 - 1000, t_fail),
        ])

        def fail_base_replace(src, dst):
            if dst == self.base_path:
                raise OSError("disk full")
            return orig_replace(src, dst)

        with mock.patch("rf_watchdog.os.replace", side_effect=fail_base_replace), \
             mock.patch("rf_watchdog.time.time", return_value=t_fail), \
             mock.patch("rf_watchdog.time.monotonic", return_value=100.0 + 2 * rf_watchdog.WATCH_STATE_FLUSH_S):
            with self.assertRaises(OSError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertAlmostEqual(rf_watchdog._persisted_watch_last[watched_key], t_flush, places=3)

        # Next cycle retries and flushes successfully.
        with mock.patch("rf_watchdog.time.time", return_value=t_fail + 10.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=110.0 + 2 * rf_watchdog.WATCH_STATE_FLUSH_S):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertAlmostEqual(rf_watchdog._persisted_watch_last[watched_key], t_fail, places=3)

    def test_cow_staging_avoids_copies_on_steady_cycle_and_preserves_rollback_on_disk_failure(self):
        import copy

        t0 = 1_750_000_000.0
        self._insert_wifi([
            ("aa:00:00:00:00:01", "NetA", 1, 2412, -50, "WPA2", "V", t0, t0),
            ("aa:00:00:00:00:02", "NetB", 6, 2437, -55, "WPA2", "V", t0, t0),
        ])
        base = {
            "bssids": {
                "aa:00:00:00:00:01": {"ssid": "NetA", "first": t0},
                "aa:00:00:00:00:02": {"ssid": "NetB", "first": t0},
            },
            "ssid_bss": {
                "NetA": {"aa:00:00:00:00:01": 2412},
                "NetB": {"aa:00:00:00:00:02": 2437},
            },
        }
        alerts = [{"ts": "t0", "sev": "INFO", "rule": "EXISTING", "data": "prior", "_pushed": t0}]

        # Steady cycle returns the exact same base and alerts objects without copying.
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 10.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=100.0):
            next_base, next_alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertIs(next_base, base)
        self.assertIs(next_alerts, alerts)

        # Mutated cycle touching only NetA leaves bssids and NetB sub-dict uncopied.
        self._insert_wifi([
            ("aa:00:00:00:00:01", "NetA", 11, 2462, -50, "WPA2", "V", t0, t0 + 20.0),
        ])
        orig_bssids = base["bssids"]
        orig_netb = base["ssid_bss"]["NetB"]
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 20.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=110.0):
            next_base, next_alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertIs(next_base["bssids"], orig_bssids)
        self.assertIs(next_base["ssid_bss"]["NetB"], orig_netb)
        self.assertEqual(next_base["ssid_bss"]["NetA"]["aa:00:00:00:00:01"], 2462)
        self.assertEqual(base["ssid_bss"]["NetA"]["aa:00:00:00:00:01"], 2412)

        # Failed os.replace(OUT) leaves caller base and unstamped caller alerts completely untouched.
        unstamped_alerts = [{"ts": "t1", "sev": "INFO", "rule": "UNSTAMPED", "data": "pending"}]
        base_before = copy.deepcopy(next_base)
        alerts_before = copy.deepcopy(unstamped_alerts)
        self._insert_wifi([
            ("aa:00:00:00:00:03", "NetC", 1, 2412, -50, "WPA2", "V", t0 + 30.0, t0 + 30.0),
        ])
        with mock.patch("rf_watchdog.os.replace", side_effect=OSError("io error")), \
             mock.patch("rf_watchdog.time.time", return_value=t0 + 30.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=120.0):
            with self.assertRaises(OSError):
                rf_watchdog.run_cycle(next_base, unstamped_alerts, dirty=False)
        self.assertEqual(next_base, base_before)
        self.assertEqual(unstamped_alerts, alerts_before)
        self.assertNotIn("_pushed", unstamped_alerts[0])

    def test_fresh_monotonic_low_uptime_backward_clock_and_eviction(self):
        # 1) Low uptime right after boot (<900s): first alert must NOT be suppressed.
        with mock.patch("rf_watchdog.time.monotonic", return_value=5.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "k-boot", cool=900))
        with mock.patch("rf_watchdog.time.monotonic", return_value=10.0):
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "k-boot", cool=900))
        with mock.patch("rf_watchdog.time.monotonic", return_value=905.0):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "k-boot", cool=900))

        # 2) Backward wall-clock jump of 3600s must not extend cooldown beyond 900s monotonic time.
        rf_watchdog.ALERT_T.clear()
        with mock.patch("rf_watchdog.time.time", return_value=1_750_000_000.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=1000.0):
            self.assertTrue(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa", cool=900))
        with mock.patch("rf_watchdog.time.time", return_value=1_750_000_000.0 - 3600.0), \
             mock.patch("rf_watchdog.time.monotonic", return_value=1901.0):
            self.assertTrue(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa", cool=900))

        # 3) Expired ALERT_T keys are evicted by fresh() and once per cycle in run_cycle().
        rf_watchdog.ALERT_T.clear()
        with mock.patch("rf_watchdog.time.monotonic", return_value=100.0):
            for i in range(50):
                self.assertTrue(rf_watchdog.fresh("NEW_RULE", f"k-{i}", cool=10))
        self.assertEqual(len(rf_watchdog.ALERT_T), 50)
        with mock.patch("rf_watchdog.time.monotonic", return_value=111.0):
            self.assertTrue(rf_watchdog.fresh("NEW_RULE", "k-live", cool=900))
        self.assertEqual(len(rf_watchdog.ALERT_T), 1)

        # run_cycle() also prunes expired ALERT_T keys even when fresh() is not called.
        with mock.patch("rf_watchdog.time.monotonic", return_value=1020.0):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
        self.assertEqual(rf_watchdog.ALERT_T, {})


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
            "_last_prune_mono": rf_watchdog._last_prune_mono,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)
        self._orig_persisted_watch_last = dict(rf_watchdog._persisted_watch_last)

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
        rf_watchdog._last_prune_mono = None
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._persisted_watch_last.clear()

    def tearDown(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._persisted_watch_last.clear()
        rf_watchdog._persisted_watch_last.update(self._orig_persisted_watch_last)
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
