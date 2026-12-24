#!/usr/bin/env python3
"""Unit tests for GNSS status derivation in deck/rf_collector.py gnss_poll()."""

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

import rf_collector  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after one iteration."""


class TestRfCollectorGnssPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_gnss_poll_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.oui_path = os.path.join(self.tmpdir, "oui.txt")
        self.gnss_jsonl = os.path.join(self.tmpdir, "gnss.jsonl")
        with open(self.oui_path, "w", encoding="utf-8") as fh:
            fh.write("")

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_oui = rf_collector.OUI
        self._orig_gnss_jsonl = rf_collector.GNSS_JSONL

        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.OUI = self.oui_path
        rf_collector.GNSS_JSONL = self.gnss_jsonl

        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector.OUI = self._orig_oui
        rf_collector.GNSS_JSONL = self._orig_gnss_jsonl
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _touch_jsonl(self, mtime):
        with open(self.gnss_jsonl, "w", encoding="utf-8") as fh:
            fh.write('{"type":"nofix","fix":0}\n')
        os.utime(self.gnss_jsonl, (mtime, mtime))

    def test_live_when_latest_fix_within_fresh_window(self):
        now = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?,?,?,?,?,?)",
            (now - 30.0, 37.421998, -122.084000, 10.5, None, None),
        )
        self.db.commit()

        st = {}
        status = rf_collector.gnss_poll(self.db, st, now=now)
        self.assertEqual(status, "LIVE")
        self.assertEqual(st, {"gnss": "LIVE"})

    def test_standby_stale_when_latest_fix_older_than_fresh_window(self):
        now = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?,?,?,?,?,?)",
            (now - rf_collector.GNSS_FRESH_S - 10.0, 37.421998, -122.084000, 10.5, None, None),
        )
        self.db.commit()
        # Even if gnss.jsonl is fresh, an older recorded fix reports STANDBY_STALE.
        self._touch_jsonl(now - 5.0)

        st = {}
        status = rf_collector.gnss_poll(self.db, st, now=now)
        self.assertEqual(status, "STANDBY_STALE")
        self.assertEqual(st, {"gnss": "STANDBY_STALE"})

    def test_standby_no_fix_when_jsonl_fresh_without_db_fixes(self):
        now = 1_750_000_000.0
        self._touch_jsonl(now - 10.0)

        st = {}
        status = rf_collector.gnss_poll(self.db, st, now=now)
        self.assertEqual(status, "STANDBY_NO_FIX")
        self.assertEqual(st, {"gnss": "STANDBY_NO_FIX"})

    def test_standby_no_client_path_when_no_fixes_and_jsonl_missing_or_stale(self):
        now = 1_750_000_000.0

        # Missing gnss.jsonl
        st_missing = {}
        self.assertEqual(
            rf_collector.gnss_poll(self.db, st_missing, now=now),
            "STANDBY_NO_CLIENT_PATH",
        )
        self.assertEqual(st_missing, {"gnss": "STANDBY_NO_CLIENT_PATH"})

        # Stale gnss.jsonl
        self._touch_jsonl(now - rf_collector.GNSS_FRESH_S - 5.0)
        st_stale = {}
        self.assertEqual(
            rf_collector.gnss_poll(self.db, st_stale, now=now),
            "STANDBY_NO_CLIENT_PATH",
        )
        self.assertEqual(st_stale, {"gnss": "STANDBY_NO_CLIENT_PATH"})

    def test_missing_gnss_table_handled_without_raising(self):
        now = 1_750_000_000.0
        bare_db = sqlite3.connect(":memory:")
        try:
            st_no_file = {}
            self.assertEqual(
                rf_collector.gnss_poll(bare_db, st_no_file, now=now),
                "STANDBY_NO_CLIENT_PATH",
            )
            self.assertEqual(st_no_file, {"gnss": "STANDBY_NO_CLIENT_PATH"})

            self._touch_jsonl(now - 5.0)
            st_fresh_file = {}
            self.assertEqual(
                rf_collector.gnss_poll(bare_db, st_fresh_file, now=now),
                "STANDBY_NO_FIX",
            )
            self.assertEqual(st_fresh_file, {"gnss": "STANDBY_NO_FIX"})
        finally:
            bare_db.close()

    def test_main_uses_gnss_poll_and_preserves_deck_state_keys(self):
        now = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?,?,?,?,?,?)",
            (now - 15.0, 37.421998, -122.084000, 10.5, None, None),
        )
        self.db.commit()
        self.db.close()

        scan_output = "bssid / frequency / signal level / flags / ssid\naa:bb:cc:11:22:33\t2437\t-58\t[WPA2]\tCorpWiFi\n"

        with (
            mock.patch.object(rf_collector, "wpa", side_effect=lambda cmd: scan_output if cmd == "SCAN_RESULTS" else "OK"),
            mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})),
            mock.patch.object(rf_collector, "lte_poll", side_effect=lambda db, st: st.update({"lte": "UNAVAILABLE", "lte_cells": []})),
            mock.patch.object(rf_collector.time, "time", return_value=now),
            mock.patch.object(rf_collector.time, "monotonic", return_value=10.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_StopLoop()),
            self.assertRaises(_StopLoop),
        ):
            rf_collector.main()

        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)

        self.assertEqual(state["gnss"], "LIVE")
        self.assertEqual(
            set(state.keys()),
            {"ts", "wifi", "wifi_networks", "wifi_5ghz_seen", "rtl_sdr", "sdcard", "lte", "lte_cells", "ble", "gnss"},
        )


if __name__ == "__main__":
    unittest.main()
