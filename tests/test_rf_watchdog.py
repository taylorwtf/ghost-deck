#!/usr/bin/env python3
"""Unit tests for rf_watchdog watchlist evaluation, timestamp ordering, and alert payload."""

import ast
import inspect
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
sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


def _init_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    return conn


class _StopAfterOneCycle(Exception):
    pass


class TestRfWatchdogWatchlist(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.db = _init_watchdog_db(self.db_path)
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        self.db.close()
        rf_watchdog.ALERT_T.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_reappearance_emits_data_and_key_and_logs_event(self):
        bssid = "aa:bb:cc:dd:ee:01"
        watch_key = f"w:{bssid}"
        now_ts = 1_700_000_000.0
        prev_last = now_ts - 2400.0  # 40 minutes ago
        curr_last = now_ts - 10.0

        self.db.execute("INSERT INTO watch VALUES (?, ?)", (watch_key, prev_last))
        self.db.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "TargetNet", 6, 2437, -55, "WPA2", "Vendor", prev_last, curr_last),
        )
        self.db.commit()

        base = {"bssids": {}, "ssid_bss": {}, "watch_state": {watch_key: {"last": prev_last}}}
        alerts = []

        rf_watchdog.check_watchlist(self.db, base, alerts, now_ts)

        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["sev"], "HIGH")
        self.assertEqual(alert["rule"], "WATCHLIST_SEEN")
        self.assertEqual(alert["key"], watch_key)
        self.assertEqual(alert["data"], f"{watch_key} back after 39m offline")
        self.assertNotIn("msg", alert)
        self.assertEqual(base["watch_state"][watch_key]["last"], curr_last)

        ev = self.db.execute("SELECT ts, src, kind, data FROM events").fetchall()
        self.assertEqual(ev, [(now_ts, "watch", "WATCHLIST_SEEN", watch_key)])

    def test_cooldown_deduplicates_by_watch_key_across_minute_changes(self):
        bssid = "aa:bb:cc:dd:ee:02"
        watch_key = f"w:{bssid}"
        base_ts = 1_700_000_000.0

        self.db.execute("INSERT INTO watch VALUES (?, ?)", (watch_key, base_ts - 3600))
        self.db.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "TargetNet", 6, 2437, -55, "WPA2", "Vendor", base_ts - 3600, base_ts - 5),
        )
        self.db.commit()

        alerts = []
        # First appearance: 35m offline
        base1 = {"bssids": {}, "ssid_bss": {}, "watch_state": {watch_key: {"last": base_ts - 2105}}}
        with mock.patch.object(rf_watchdog.time, "time", return_value=base_ts):
            rf_watchdog.check_watchlist(self.db, base1, alerts, base_ts)
        self.assertEqual(len(alerts), 1)
        self.assertIn("35m offline", alerts[0]["data"])

        # Second appearance 60s later with a different offline duration string (36m offline):
        # cooldown must deduplicate by stable key k rather than the formatted text.
        later_ts = base_ts + 60.0
        self.db.execute("UPDATE wifi SET last=? WHERE bssid=?", (later_ts - 5, bssid))
        self.db.commit()
        base2 = {"bssids": {}, "ssid_bss": {}, "watch_state": {watch_key: {"last": later_ts - 2165}}}
        with mock.patch.object(rf_watchdog.time, "time", return_value=later_ts):
            rf_watchdog.check_watchlist(self.db, base2, alerts, later_ts)
        self.assertEqual(len(alerts), 1)

    def test_absent_bssid_and_first_seen_seed_without_alerting(self):
        present_bssid = "aa:bb:cc:dd:ee:03"
        present_key = f"w:{present_bssid}"
        absent_key = "w:aa:bb:cc:dd:ee:04"
        stale_key = "w:aa:bb:cc:dd:ee:99"
        now_ts = 1_700_000_000.0

        self.db.execute("INSERT INTO watch VALUES (?, ?)", (present_key, now_ts - 100))
        self.db.execute("INSERT INTO watch VALUES (?, ?)", (absent_key, now_ts - 100))
        self.db.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (present_bssid, "SeedNet", 1, 2412, -60, "WPA2", "Vendor", now_ts - 50, now_ts - 5),
        )
        self.db.commit()

        base = {"bssids": {}, "ssid_bss": {}, "watch_state": {stale_key: {"last": now_ts - 5000}}}
        alerts = []

        rf_watchdog.check_watchlist(self.db, base, alerts, now_ts)

        self.assertEqual(alerts, [])
        self.assertEqual(base["watch_state"], {present_key: {"last": now_ts - 5}})
        self.assertNotIn(absent_key, base["watch_state"])
        self.assertNotIn(stale_key, base["watch_state"])

    def test_reset_base_reinitializes_watch_state_cleanly(self):
        bssid = "aa:bb:cc:dd:ee:05"
        watch_key = f"w:{bssid}"
        now_ts = 1_700_000_000.0

        self.db.execute("INSERT INTO watch VALUES (?, ?)", (watch_key, now_ts - 100))
        self.db.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "ResetNet", 11, 2462, -62, "WPA2", "Vendor", now_ts - 50, now_ts - 2),
        )
        self.db.commit()

        # Matches the dict created when wd_reset clears base in main()
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        rf_watchdog.check_watchlist(self.db, base, alerts, now_ts)

        self.assertEqual(alerts, [])
        self.assertEqual(base["watch_state"], {watch_key: {"last": now_ts - 2}})

    def test_main_cycle_one_fires_watchlist_alert_and_pushes_to_ha(self):
        bssid = "aa:bb:cc:dd:ee:06"
        watch_key = f"w:{bssid}"
        now_ts = 1_700_000_000.0
        prev_last = now_ts - 2400.0
        curr_last = now_ts - 5.0

        self.db.execute("INSERT INTO watch VALUES (?, ?)", (watch_key, prev_last))
        self.db.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "CycleOneNet", 6, 2437, -50, "WPA2", "Vendor", prev_last, curr_last),
        )
        self.db.commit()

        base_path = os.path.join(self.tmpdir, "watchdog.json")
        out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        state_path = os.path.join(self.tmpdir, "deck_state.json")

        with open(base_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "bssids": {bssid: {"ssid": "CycleOneNet", "first": prev_last}},
                    "ssid_bss": {"CycleOneNet": [[bssid, 2437]]},
                    "watch_state": {watch_key: {"last": prev_last}},
                },
                fh,
            )
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        ha_calls = []

        def fake_ha_push(entity, state, attrs):
            ha_calls.append((entity, state, attrs))

        orig_hb = rf_watchdog._hb
        try:
            rf_watchdog._hb = 0
            with (
                mock.patch.object(rf_watchdog, "DB", self.db_path),
                mock.patch.object(rf_watchdog, "BASE", base_path),
                mock.patch.object(rf_watchdog, "OUT", out_path),
                mock.patch.object(rf_watchdog, "STATE", state_path),
                mock.patch.object(rf_watchdog, "ha_push", side_effect=fake_ha_push),
                mock.patch.object(rf_watchdog.time, "time", return_value=now_ts),
                mock.patch.object(rf_watchdog.time, "sleep", side_effect=_StopAfterOneCycle),
            ):
                with self.assertRaises(_StopAfterOneCycle):
                    rf_watchdog.main()
        finally:
            rf_watchdog._hb = orig_hb

        with open(out_path, encoding="utf-8") as fh:
            out_state = json.load(fh)
        wl_alerts = [a for a in out_state["alerts"] if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["key"], watch_key)
        self.assertIn("back after 39m offline", wl_alerts[0]["data"])
        self.assertNotIn("msg", wl_alerts[0])

        alert_pushes = [c for c in ha_calls if c[0] == "sensor.rfdeck_alert" and c[1] == "WATCHLIST_SEEN"]
        self.assertEqual(len(alert_pushes), 1)
        self.assertEqual(alert_pushes[0][2]["key"], watch_key)
        self.assertEqual(alert_pushes[0][2]["data"], wl_alerts[0]["data"])

        ev = self.db.execute("SELECT ts, src, kind, data FROM events WHERE kind='WATCHLIST_SEEN'").fetchall()
        self.assertEqual(ev, [(now_ts, "watch", "WATCHLIST_SEEN", watch_key)])

        with open(base_path, encoding="utf-8") as fh:
            persisted_base = json.load(fh)
        self.assertEqual(persisted_base["watch_state"][watch_key]["last"], curr_last)

    def test_ts_assigned_before_first_use_in_main(self):
        tree = ast.parse(inspect.getsource(rf_watchdog.main))
        main_fn = tree.body[0]
        first_assign_line = None
        load_lines = []
        for node in ast.walk(main_fn):
            if isinstance(node, ast.Name) and node.id == "ts":
                if isinstance(node.ctx, ast.Store):
                    if first_assign_line is None or node.lineno < first_assign_line:
                        first_assign_line = node.lineno
                elif isinstance(node.ctx, ast.Load):
                    load_lines.append(node.lineno)
        self.assertIsNotNone(first_assign_line)
        uses_before_assign = [ln for ln in load_lines if ln < first_assign_line]
        self.assertEqual(uses_before_assign, [])


if __name__ == "__main__":
    unittest.main()
