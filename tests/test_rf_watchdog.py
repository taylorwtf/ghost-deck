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
        self.assertIn("w:de:ad:be:ef:00:01", wl_alerts[0]["msg"])
        self.assertTrue(wrote)
        self.assertNotIn("w:stale:key", base["watch_state"])
        self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], now_ts - 10, places=3)

        # Verify no per-key SELECT last FROM wifi WHERE bssid=? queries were executed.
        per_key_queries = [q for q in executed_sql if "WHERE bssid" in q or "where bssid" in q]
        self.assertEqual(per_key_queries, [])

        # Next cycle with identical wifi timestamps and watch table should not mark dirty.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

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

    def test_per_cell_mib_baselines_switching_between_cells_emits_no_reconfig(self):
        fp_208 = {
            "dl_bw": "n25",
            "phich": "oneSixth",
            "part_earfcn": "0",
            "sched_br": 0,
            "siunchanged": False,
        }
        fp_367 = {
            "dl_bw": "n50",
            "phich": "one",
            "part_earfcn": "1",
            "sched_br": 2,
            "siunchanged": True,
        }
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        # Cycle 1: observe PCI 208 @ EARFCN 2000
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "last": fp_208,
                "fps": [fp_208],
                "by_cell": {
                    "208:2000": {"pci": 208, "earfcn": 2000, "ts": time.time(), "fp": fp_208},
                },
            }, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["mib_by_cell"]["208:2000"], fp_208)
        self.assertEqual([a["key"] for a in alerts if a["rule"] == "MIB_BASELINE"], ["MIB:208:2000"])
        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])

        # Cycle 2: switch to PCI 367 @ EARFCN 2000 with different MIB fingerprint
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "last": fp_367,
                "fps": [fp_367],
                "by_cell": {
                    "367:2000": {"pci": 367, "earfcn": 2000, "ts": time.time(), "fp": fp_367},
                },
            }, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["mib_by_cell"]["208:2000"], fp_208)
        self.assertEqual(base["mib_by_cell"]["367:2000"], fp_367)
        self.assertEqual(
            [a["key"] for a in alerts if a["rule"] == "MIB_BASELINE"],
            ["MIB:208:2000", "MIB:367:2000"],
        )
        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])

        # Cycle 3: switch back to both cells unchanged -> zero alerts, no watchdog.json rewrite
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "last": fp_208,
                "fps": [fp_367, fp_208],
                "by_cell": {
                    "208:2000": {"pci": 208, "earfcn": 2000, "ts": time.time(), "fp": fp_208},
                    "367:2000": {"pci": 367, "earfcn": 2000, "ts": time.time(), "fp": fp_367},
                },
            }, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertEqual(len([a for a in alerts if a["rule"] == "MIB_BASELINE"]), 2)
        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])
        self.assertEqual(self._fetch_events("CELL_RECONFIG"), [])

    def test_same_cell_mib_changes_fire_high_cell_reconfig_and_log_sqlite(self):
        import re

        fp = {
            "dl_bw": "n25",
            "phich": "oneSixth",
            "part_earfcn": "0",
            "sched_br": 0,
            "siunchanged": False,
        }
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "last": fp,
                "by_cell": {"208:2000": {"pci": 208, "earfcn": 2000, "ts": time.time(), "fp": fp}},
            }, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])

        mutations = [
            ("dl_bw", "n50"),
            ("phich", "one"),
            ("part_earfcn", "1"),
            ("sched_br", 3),
            ("siunchanged", True),
        ]
        earfcn_re = re.compile(r"(?:earfcn|EARFCN)[^0-9]{0,3}([0-9]{1,5})")
        for idx, (field, new_val) in enumerate(mutations, start=1):
            fp = dict(fp)
            fp[field] = new_val
            with open(self.mib_obs_path, "w", encoding="utf-8") as f:
                json.dump({
                    "ts": time.time(),
                    "last": fp,
                    "by_cell": {"208:2000": {"pci": 208, "earfcn": 2000, "ts": time.time(), "fp": fp}},
                }, f)
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
            self.assertEqual(len(reconfigs), idx)
            latest = reconfigs[-1]
            self.assertEqual(latest["sev"], "HIGH")
            self.assertEqual(latest["key"], "MIB:208:2000")
            self.assertIn("PCI 208", latest["data"])
            self.assertIn("EARFCN 2000", latest["data"])
            self.assertIn(field, latest["data"])

            events = self._fetch_events("CELL_RECONFIG")
            self.assertEqual(len(events), idx)
            evt_json = events[-1][3]
            evt_data = json.loads(evt_json)
            self.assertEqual(evt_data["pci"], 208)
            self.assertEqual(evt_data["earfcn"], 2000)
            self.assertEqual(evt_data[field], new_val)
            m = earfcn_re.search(evt_json)
            self.assertIsNotNone(m)
            self.assertEqual(int(m.group(1)), 2000)

    def test_legacy_base_mib_migration_and_legacy_mib_obs_fallback(self):
        fp1 = {"dl_bw": "n25", "phich": "oneSixth", "part_earfcn": "0"}
        fp2 = {"dl_bw": "n50", "phich": "oneSixth", "part_earfcn": "0"}
        legacy_base = {
            "bssids": {},
            "ssid_bss": {},
            "mib": fp1,
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(legacy_base, f)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertNotIn("mib", base)
        self.assertEqual(base["mib_by_cell"]["legacy"], fp1)

        # Unchanged legacy mib_obs.json containing only "last" -> no alert, persists migration once
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp1}, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=dirty)
        self.assertTrue(wrote)
        self.assertEqual([a for a in alerts if a["rule"] in ("MIB_BASELINE", "CELL_RECONFIG")], [])

        # Subsequent unchanged cycle skips writing watchdog.json
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

        # Reloading migrated file reports dirty=False
        _, dirty_after = rf_watchdog.load_base(self.base_path)
        self.assertFalse(dirty_after)

        # Changed legacy mib_obs.json fires CELL_RECONFIG
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": fp2}, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfigs), 1)
        self.assertEqual(reconfigs[0]["sev"], "HIGH")
        self.assertEqual(base["mib_by_cell"]["legacy"], fp2)

        # Corrupt non-dict mib_by_cell is reset by normalize_base()
        corrupt_base, corrupt_dirty = rf_watchdog.normalize_base(
            {"bssids": {}, "ssid_bss": {}, "mib_by_cell": "bad"}
        )
        self.assertTrue(corrupt_dirty)
        self.assertEqual(corrupt_base["mib_by_cell"], {})

    def test_new_cell_keys_include_earfcn_and_format_tac_zero(self):
        now_ts = time.time()
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        # Cycle 1: PCI 208 with tac=None on EARFCN 2000
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 208, "earfcn": 2000, "tac": None, "t": now_ts}]}, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        new_cells = [a for a in alerts if a["rule"] == "NEW_CELL"]
        self.assertEqual(len(new_cells), 1)
        self.assertEqual(new_cells[0]["key"], "CELL:208:2000:?")
        self.assertIn("TAC unknown", new_cells[0]["data"])
        self.assertIn("208:2000:?", base["cells"])

        # Cycle 2: Same PCI 208 with tac=None on EARFCN 6300 must not collide
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 208, "earfcn": 6300, "tac": None, "t": now_ts}]}, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        new_cells = [a for a in alerts if a["rule"] == "NEW_CELL"]
        self.assertEqual(len(new_cells), 2)
        self.assertEqual(new_cells[1]["key"], "CELL:208:6300:?")
        self.assertIn("208:6300:?", base["cells"])

        # Cycle 3: Cell with tac == 0 must render "TAC 0" rather than "TAC unknown"
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 367, "earfcn": 2000, "tac": 0, "t": now_ts}]}, f)
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        new_cells = [a for a in alerts if a["rule"] == "NEW_CELL"]
        self.assertEqual(len(new_cells), 3)
        self.assertEqual(new_cells[2]["key"], "CELL:367:2000:0")
        self.assertIn("TAC 0", new_cells[2]["data"])
        self.assertNotIn("TAC unknown", new_cells[2]["data"])

        # Cycle 4: Unchanged cell list skips writing watchdog.json
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertEqual(
            [e[3] for e in self._fetch_events("NEW_CELL")],
            ["208:2000:?", "208:6300:?", "367:2000:0"],
        )

    def test_end_to_end_lte_decode_to_rf_watchdog_multi_cell_and_reconfig(self):
        import struct
        import lte_decode

        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        decode_state_f = os.path.join(self.tmpdir, "decode_state.json")
        decoded_cells_f = os.path.join(self.tmpdir, "decoded_cells.json")
        phy_f = os.path.join(self.tmpdir, "phy_rssi.json")

        def _dlf(log_type, body, qc_time=0x1000000000):
            return struct.pack("<HHQ", 12 + len(body), log_type, qc_time) + body

        def _rrc_ota(pci, earfcn, sfn, chtype, msg):
            return struct.pack("<BBBBH", 2, 10, 0, 0, pci) + struct.pack(
                "<HHBH", earfcn, sfn, chtype, len(msg)
            ) + msg

        def _fake_adec(cls_name, data, maxoff=3):
            if cls_name != "BCCH_BCH_Message":
                return None
            if data == b"MIB_208_V1":
                return {"message": {
                    "dl-Bandwidth": "n25",
                    "phich-Config": {"phich-Resource": "oneSixth"},
                    "schedulingInfoSIB1-BR-r13": 0,
                    "systemInfoUnchanged-BR-r15": False,
                    "partEARFCN-r17": ("n0", 0),
                }}
            if data == b"MIB_367_V1":
                return {"message": {
                    "dl-Bandwidth": "n50",
                    "phich-Config": {"phich-Resource": "one"},
                    "schedulingInfoSIB1-BR-r13": 1,
                    "systemInfoUnchanged-BR-r15": True,
                    "partEARFCN-r17": ("n1", 1),
                }}
            if data == b"MIB_208_V2":
                return {"message": {
                    "dl-Bandwidth": "n100",
                    "phich-Config": {"phich-Resource": "oneSixth"},
                    "schedulingInfoSIB1-BR-r13": 0,
                    "systemInfoUnchanged-BR-r15": False,
                    "partEARFCN-r17": ("n0", 0),
                }}
            return None

        patch_map = {
            "RING": ring_dir,
            "RINGS": [ring_dir],
            "RFDB": self.db_path,
            "LTE_STATE": self.lte_state_path,
            "STATE_F": decode_state_f,
            "CELLS_F": decoded_cells_f,
            "MIB_F": self.mib_obs_path,
            "PAGE_F": self.paging_obs_path,
            "PHY_F": phy_f,
        }
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        with mock.patch.multiple(lte_decode, **patch_map), \
             mock.patch.object(lte_decode, "_adec", side_effect=_fake_adec):
            # Pass 1: PCI 208 @ EARFCN 2000
            with open(os.path.join(ring_dir, "0001.dlf"), "wb") as fh:
                fh.write(_dlf(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota(208, 2000, 1, lte_decode.CH_BCCH_BCH, b"MIB_208_V1"),
                ))
            lte_decode.decode_once()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])

            # Pass 2: switch to PCI 367 @ EARFCN 2000 (different MIB) -> zero CELL_RECONFIG
            with open(os.path.join(ring_dir, "0002.dlf"), "wb") as fh:
                fh.write(_dlf(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota(367, 2000, 2, lte_decode.CH_BCCH_BCH, b"MIB_367_V1"),
                ))
            lte_decode.decode_once()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])
            self.assertEqual(
                sorted(a["key"] for a in alerts if a["rule"] == "MIB_BASELINE"),
                ["MIB:208:2000", "MIB:367:2000"],
            )

            # Pass 3: switch back to PCI 208 @ EARFCN 2000 with same MIB -> zero CELL_RECONFIG
            with open(os.path.join(ring_dir, "0003.dlf"), "wb") as fh:
                fh.write(_dlf(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota(208, 2000, 3, lte_decode.CH_BCCH_BCH, b"MIB_208_V1"),
                ))
            lte_decode.decode_once()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])

            # Pass 4: PCI 208 @ EARFCN 2000 changes dl_bw n25 -> n100 -> HIGH CELL_RECONFIG
            with open(os.path.join(ring_dir, "0004.dlf"), "wb") as fh:
                fh.write(_dlf(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota(208, 2000, 4, lte_decode.CH_BCCH_BCH, b"MIB_208_V2"),
                ))
            lte_decode.decode_once()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
            self.assertEqual(len(reconfigs), 1)
            self.assertEqual(reconfigs[0]["sev"], "HIGH")
            self.assertEqual(reconfigs[0]["key"], "MIB:208:2000")
            self.assertIn("PCI 208 EARFCN 2000", reconfigs[0]["data"])
            self.assertIn("dl_bw n25->n100", reconfigs[0]["data"])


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
