#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py: watchlist cycle-1 firing, payload key, monotonic cooldowns, wd_reset, and error logging."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception to exit rf_watchdog.main() after a fixed number of cycles."""


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        self._orig = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "_hb": rf_watchdog._hb,
        }
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        for attr, val in self._orig.items():
            setattr(rf_watchdog, attr, val)
        rf_watchdog.ALERT_T.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_cycles(self, count=1, on_sleep=None):
        seen = {"n": 0}

        def _fake_sleep(_sec):
            seen["n"] += 1
            if on_sleep is not None:
                on_sleep(seen["n"])
            if seen["n"] >= count:
                raise _StopLoop()

        with mock.patch.object(rf_watchdog.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_watchdog.main()

    def test_watchlist_seen_fires_on_cycle_1_with_data_payload_for_ha_push(self):
        now_ts = 1_700_000_000.0
        bssid = "aa:bb:cc:dd:ee:ff"
        watch_key = f"w:{bssid}"
        prev_seen = now_ts - 3600.0  # 60 minutes ago (> 1800s gap)
        reappeared = now_ts - 10.0   # 10 seconds ago (< 300s window)

        with open(self.base_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "bssids": {bssid: {"ssid": "TargetNet", "first": prev_seen}},
                    "ssid_bss": {"TargetNet": [[bssid, 2412]]},
                    "watch_state": {watch_key: {"last": prev_seen}},
                },
                fh,
            )

        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES(?, ?)", (watch_key, prev_seen))
        conn.execute(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "TargetNet", 1, 2412, -55, "WPA2", "Vendor", prev_seen, reappeared),
        )
        conn.commit()
        conn.close()

        pushed = []

        def _fake_ha_push(entity, state, attrs):
            pushed.append((entity, state, attrs))

        with mock.patch.object(rf_watchdog.time, "time", return_value=now_ts), \
             mock.patch.object(rf_watchdog.time, "monotonic", return_value=10.0), \
             mock.patch.object(rf_watchdog, "ha_push", side_effect=_fake_ha_push):
            self._run_cycles(count=1)

        with open(self.out_path, "r", encoding="utf-8") as fh:
            out_state = json.load(fh)
        wl_alerts = [a for a in out_state["alerts"] if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1, f"Expected 1 WATCHLIST_SEEN alert on cycle 1, got {out_state['alerts']}")
        self.assertIn("data", wl_alerts[0])
        self.assertNotIn("msg", wl_alerts[0])
        self.assertIn(watch_key, wl_alerts[0]["data"])
        self.assertIn("back after 59m offline", wl_alerts[0]["data"])

        ha_wl = [attrs for entity, state, attrs in pushed if entity == "sensor.rfdeck_alert" and state == "WATCHLIST_SEEN"]
        self.assertEqual(len(ha_wl), 1)
        self.assertEqual(ha_wl[0]["data"], wl_alerts[0]["data"])
        self.assertIsNotNone(ha_wl[0]["data"])

        conn = sqlite3.connect(self.db_path)
        events = conn.execute("SELECT ts, src, kind, data FROM events WHERE kind='WATCHLIST_SEEN'").fetchall()
        conn.close()
        self.assertEqual(events, [(now_ts, "watch", "WATCHLIST_SEEN", watch_key)])

        with open(self.base_path, "r", encoding="utf-8") as fh:
            saved_base = json.load(fh)
        self.assertEqual(saved_base["watch_state"][watch_key]["last"], reappeared)

    def test_fresh_monotonic_cooldown_immune_to_wall_clock_jumps_and_early_boot(self):
        # Early boot: time.monotonic() starts near 0 (< 900s default cooldown)
        wall_clock = [1_700_000_000.0]
        mono_clock = [5.0]

        with mock.patch.object(rf_watchdog.time, "time", side_effect=lambda: wall_clock[0]), \
             mock.patch.object(rf_watchdog.time, "monotonic", side_effect=lambda: mono_clock[0]):
            # First alert right after boot must NOT be suppressed
            self.assertTrue(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa:bb", cool=900))
            # Duplicate immediately suppressed
            self.assertFalse(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa:bb", cool=900))

            # Simulate SNTP stepping wall clock forward by +2 hours while monotonic advances only 100s
            wall_clock[0] += 7200.0
            mono_clock[0] += 100.0
            self.assertFalse(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa:bb", cool=900))

            # Simulate SNTP stepping wall clock backward by -10 years while monotonic passes 900s
            wall_clock[0] -= 315_360_000.0
            mono_clock[0] += 800.0  # total elapsed monotonic = 900.0s
            self.assertTrue(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa:bb", cool=900))

            # Immediately suppressed again despite backward wall-clock time
            self.assertFalse(rf_watchdog.fresh("WATCHLIST_SEEN", "w:aa:bb", cool=900))

    def test_wd_reset_clears_alert_t_cooldowns(self):
        mono_clock = [1000.0]
        with mock.patch.object(rf_watchdog.time, "monotonic", side_effect=lambda: mono_clock[0]):
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "corp:aa:bb", cool=900))
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "corp:aa:bb", cool=900))
            self.assertTrue(len(rf_watchdog.ALERT_T) > 0)

            with open(self.wd_reset_path, "w", encoding="utf-8") as fh:
                fh.write("1")

            with mock.patch.object(rf_watchdog, "ha_push"):
                self._run_cycles(count=1)

            self.assertFalse(os.path.exists(self.wd_reset_path))
            self.assertEqual(rf_watchdog.ALERT_T, {})
            # Same alert key can fire again immediately after operator baseline reset
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "corp:aa:bb", cool=900))

    def test_watchlist_and_adjacent_rule_exceptions_are_logged(self):
        # Drop watch table to force sqlite3.OperationalError inside watchlist rule
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE watch")
        conn.commit()
        conn.close()

        # Write corrupt JSON for mib_obs and paging_obs to trigger errors in adjacent rule blocks
        with open(self.mib_obs_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt-json")
        with open(self.paging_obs_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt-json")

        with mock.patch.object(rf_watchdog, "ha_push"):
            with self.assertLogs(rf_watchdog.LOG, level="ERROR") as logs:
                self._run_cycles(count=1)

        combined = "\n".join(logs.output)
        self.assertIn("watchlist rule failed", combined)
        self.assertIn("no such table: watch", combined)
        self.assertIn("MIB rule failed", combined)
        self.assertIn("paging rule failed", combined)


if __name__ == "__main__":
    unittest.main()
