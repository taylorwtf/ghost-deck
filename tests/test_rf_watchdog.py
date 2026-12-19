#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py deduplication, migration, watchlist fix, and dirty-gated writes."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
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

        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(evil_alerts[0]["sev"], "HIGH")
        self.assertEqual(evil_alerts[0]["key"], "EVIL_TWIN:CafeWiFi:aa:00:00:00:00:02")
        self.assertIn("aa:00:00:00:00:02@2437 vs aa:00:00:00:00:01@2412", evil_alerts[0]["data"])
        self.assertNotIn("<hidden>", base["ssid_bss"])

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

    def test_load_alerts_hydrates_without_duplicate_ha_push(self):
        persisted_state = {
            "ts": "2026-01-01T00:00:00+0000",
            "watch": "LIVE",
            "alerts": [
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "sev": "HIGH",
                    "rule": "EVIL_TWIN",
                    "key": "EVIL_TWIN:CafeWiFi:aa:00:00:00:00:02",
                    "data": "CafeWiFi: aa:00:00:00:00:02@2437 vs aa:00:00:00:00:01@2412",
                    "_pushed": 1700000000.5,
                },
                {
                    "ts": "2026-01-01T00:01:00+0000",
                    "sev": "INFO",
                    "rule": "NEW_BSSID",
                    "data": "HomeNet 11:22:33:44:55:66 ch2412",
                },
                {
                    "ts": "2026-01-01T00:02:00+0000",
                    "sev": "INFO",
                    "rule": "PAGING_SPIKE",
                    "data": "paging records 50 vs baseline 5",
                    "_pushed": None,
                },
            ],
        }
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump(persisted_state, f)

        hydrated = rf_watchdog.load_alerts()
        self.assertEqual(len(hydrated), 3)
        self.assertEqual(hydrated[0]["_pushed"], 1700000000.5)
        self.assertIsInstance(hydrated[1]["_pushed"], float)
        self.assertIsInstance(hydrated[2]["_pushed"], float)

        pushed = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushed.append((entity, state, attrs))

        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, hydrated, dirty=False)

        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert"]
        self.assertEqual(alert_pushes, [])
        self.assertEqual(len(alerts), 3)

        with open(self.out_path, "r", encoding="utf-8") as f:
            out_state = json.load(f)
        self.assertEqual([a["rule"] for a in out_state["alerts"]], ["EVIL_TWIN", "NEW_BSSID", "PAGING_SPIKE"])

        # A genuinely new alert on the next cycle is still pushed once.
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:99", "FreshNet", 1, 2412, -55, "WPA2", "V", now_ts, now_ts),
        ])
        pushed.clear()
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert"]
        self.assertEqual(len(alert_pushes), 1)
        self.assertEqual(alert_pushes[0][1], "NEW_BSSID")

    def test_load_alerts_corrupt_or_missing_fallback(self):
        # Missing file -> []
        self.assertEqual(rf_watchdog.load_alerts(os.path.join(self.tmpdir, "missing.json")), [])

        # Empty file -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write("")
        self.assertEqual(rf_watchdog.load_alerts(), [])

        # Invalid JSON -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write("{corrupt json")
        self.assertEqual(rf_watchdog.load_alerts(), [])

        # Top-level non-dict -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump(["not", "a", "dict"], f)
        self.assertEqual(rf_watchdog.load_alerts(), [])

        # Non-list alerts field -> []
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump({"alerts": "not-a-list"}, f)
        self.assertEqual(rf_watchdog.load_alerts(), [])

        # Mixed valid and non-dict entries -> keeps valid dicts only with fallback _pushed
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump({"alerts": ["bad", 123, None, {"rule": "EVIL_TWIN", "data": "x"}]}, f)
        hydrated = rf_watchdog.load_alerts()
        self.assertEqual(len(hydrated), 1)
        self.assertEqual(hydrated[0]["rule"], "EVIL_TWIN")
        self.assertIn("_pushed", hydrated[0])

    def test_wd_reset_clears_hydrated_alerts(self):
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "alerts": [
                        {"ts": "t1", "sev": "HIGH", "rule": "EVIL_TWIN", "data": "old", "_pushed": 100.0},
                    ]
                },
                f,
            )
        hydrated = rf_watchdog.load_alerts()
        self.assertEqual(len(hydrated), 1)

        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write("reset")

        pushed = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushed.append((entity, state, attrs))

        base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Old", "first": 1.0}}, "ssid_bss": {}}
        base, alerts, wrote = rf_watchdog.run_cycle(base, hydrated, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["bssids"], {})
        self.assertEqual([a["rule"] for a in alerts], ["BASELINE"])
        self.assertEqual([p[1] for p in pushed if p[0] == "sensor.rfdeck_alert"], ["BASELINE"])

        with open(self.out_path, "r", encoding="utf-8") as f:
            out_state = json.load(f)
        self.assertEqual([a["rule"] for a in out_state["alerts"]], ["BASELINE"])

    def test_sqlite_timeout_15_and_reuses_db_handle_for_mib_reconfig(self):
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": {"dl_bw": 100, "phich": 1, "part_earfcn": 1950}}, f)

        base = {
            "bssids": {},
            "ssid_bss": {},
            "mib": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950},
        }
        connect_calls = []
        orig_connect = sqlite3.connect

        def tracking_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracking_connect):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))
        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        conn = sqlite3.connect(self.db_path)
        ev_rows = conn.execute("SELECT src, kind FROM events WHERE kind='CELL_RECONFIG'").fetchall()
        conn.close()
        self.assertEqual(ev_rows, [("watchdog", "CELL_RECONFIG")])

    def test_main_survives_operational_error_and_preserves_alerts_and_dirty(self):
        # Legacy base requires migration (dirty=True).
        legacy_base = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "HomeNet", "first": 100.0}},
            "ssid_bss": {"HomeNet": [["aa:bb:cc:dd:ee:01", 2412]]},
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(legacy_base, f)

        # Pre-existing alert in watchdog_state.json that must survive restart + cold-boot DB race.
        with open(self.out_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "alerts": [
                        {
                            "ts": "2026-01-01T00:00:00+0000",
                            "sev": "HIGH",
                            "rule": "EVIL_TWIN",
                            "data": "persisted",
                            "_pushed": 1700000000.0,
                        }
                    ]
                },
                f,
            )

        # Drop wifi table to simulate cold-boot race before rf_collector creates tables.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE wifi")
        conn.commit()
        conn.close()

        pushed = []
        rf_watchdog.ha_push = lambda entity, state, attrs: pushed.append((entity, state, attrs))

        sleep_calls = []
        logged = []

        def fake_sleep(sec):
            sleep_calls.append(sec)
            if len(sleep_calls) == 1:
                # Cycle 1 failed due to missing wifi table; verify OUT was not wiped and BASE not yet migrated.
                with open(self.out_path, "r", encoding="utf-8") as f:
                    state_after_err = json.load(f)
                self.assertEqual(len(state_after_err["alerts"]), 1)
                self.assertEqual(state_after_err["alerts"][0]["rule"], "EVIL_TWIN")
                # Now create the wifi table so cycle 2 succeeds.
                _init_watchdog_db(self.db_path)
            else:
                raise KeyboardInterrupt

        with (
            mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep),
            mock.patch("rf_watchdog.log", side_effect=lambda *a: logged.append(a)),
        ):
            with self.assertRaises(KeyboardInterrupt):
                rf_watchdog.main()

        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.CYCLE])
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][0], "cycle error:")
        self.assertIsInstance(logged[0][1], sqlite3.OperationalError)

        # Cycle 2 succeeded with dirty=True preserved, so legacy ssid_bss was compacted to dict on disk.
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted_base = json.load(f)
        self.assertEqual(persisted_base["ssid_bss"]["HomeNet"], {"aa:bb:cc:dd:ee:01": 2412})

        # Persisted alert survived both the failed cycle and the successful cycle without re-pushing to HA.
        with open(self.out_path, "r", encoding="utf-8") as f:
            final_state = json.load(f)
        self.assertEqual([a["rule"] for a in final_state["alerts"]], ["EVIL_TWIN"])
        self.assertEqual([p for p in pushed if p[0] == "sensor.rfdeck_alert"], [])


if __name__ == "__main__":
    unittest.main()
