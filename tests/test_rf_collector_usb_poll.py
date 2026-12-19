"""Unit tests for RTL-SDR deduplication and deck_state hygiene in deck/rf_collector.py."""

import contextlib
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

import rf_collector


class _StopLoop(Exception):
    """Sentinel exception to stop rf_collector.main() after N iterations."""


class _CountingDB:
    """Thin wrapper around sqlite3.Connection that counts commit() calls."""

    def __init__(self, conn):
        self._conn = conn
        self.commit_count = 0

    def execute(self, sql, *args):
        return self._conn.execute(sql, *args)

    def commit(self):
        self.commit_count += 1
        return self._conn.commit()


class TestRfCollectorUsbPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_usb_poll_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.usb_root = os.path.join(self.tmpdir, "sys_usb")
        os.makedirs(self.usb_root, exist_ok=True)
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        self.db = rf_collector.db_init()

    def tearDown(self):
        with contextlib.suppress(sqlite3.Error):
            self.db.close()
        rf_collector.DB = self._orig_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _set_usb_devices(self, devices):
        """Populate fake sysfs USB device directories from [(name, vid, pid), ...]."""
        shutil.rmtree(self.usb_root, ignore_errors=True)
        os.makedirs(self.usb_root, exist_ok=True)
        vendor_paths = []
        for name, vid, pid in devices:
            dev_dir = os.path.join(self.usb_root, name)
            os.makedirs(dev_dir, exist_ok=True)
            vpath = os.path.join(dev_dir, "idVendor")
            with open(vpath, "w", encoding="utf-8") as fh:
                fh.write(vid + "\n")
            if pid is not None:
                ppath = os.path.join(dev_dir, "idProduct")
                with open(ppath, "w", encoding="utf-8") as fh:
                    fh.write(pid + "\n")
            vendor_paths.append(vpath)
        return sorted(vendor_paths)

    def _fake_glob(self, pattern):
        if pattern == "/sys/bus/usb/devices/*/idVendor":
            entries = []
            for name in sorted(os.listdir(self.usb_root)):
                vpath = os.path.join(self.usb_root, name, "idVendor")
                if os.path.exists(vpath):
                    entries.append(vpath)
            return entries
        if pattern == "/sys/block/mmcblk1":
            return []
        return []

    def _rtl_events(self):
        return self.db.execute(
            "SELECT src, kind, data FROM events ORDER BY rowid"
        ).fetchall()

    def test_repeated_usb_poll_cycles_deduplicate_events_and_keep_st_clean(self):
        self._set_usb_devices([("1-1", "0bda", "2838"), ("1-2", "1d6b", "0002")])
        seen_sdrs = set()
        counted_db = _CountingDB(self.db)

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", side_effect=[1000.0, 1015.0, 1030.0]):
            for _ in range(3):
                st = {}
                rf_collector.usb_poll(counted_db, st, seen_sdrs)
                self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
                self.assertEqual(st["sdcard"], "STANDBY")
                self.assertFalse(any(k.startswith("_sdr_") for k in st))

        self.assertEqual(self._rtl_events(), [("usb", "rtl_sdr_present", "0bda:2838")])
        self.assertEqual(seen_sdrs, {"0bda:2838"})
        self.assertEqual(counted_db.commit_count, 1)

    def test_duplicate_vid_pid_in_single_scan_inserts_once(self):
        self._set_usb_devices([("1-1", "0bda", "2838"), ("1-2", "0bda", "2838")])
        seen_sdrs = set()
        counted_db = _CountingDB(self.db)
        st = {}

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", return_value=2000.0):
            rf_collector.usb_poll(counted_db, st, seen_sdrs)

        self.assertEqual(self._rtl_events(), [("usb", "rtl_sdr_present", "0bda:2838")])
        self.assertEqual(seen_sdrs, {"0bda:2838"})
        self.assertEqual(counted_db.commit_count, 1)
        self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertFalse(any(k.startswith("_sdr_") for k in st))

    def test_multiple_distinct_sdrs_commit_once(self):
        self._set_usb_devices([("1-1", "0bda", "2832"), ("1-2", "0bda", "2838")])
        seen_sdrs = set()
        counted_db = _CountingDB(self.db)
        st = {}

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", return_value=2500.0):
            rf_collector.usb_poll(counted_db, st, seen_sdrs)

        self.assertEqual(
            self._rtl_events(),
            [
                ("usb", "rtl_sdr_present", "0bda:2832"),
                ("usb", "rtl_sdr_present", "0bda:2838"),
            ],
        )
        self.assertEqual(seen_sdrs, {"0bda:2832", "0bda:2838"})
        self.assertEqual(counted_db.commit_count, 1)

    def test_detach_and_reattach_emits_new_event(self):
        seen_sdrs = set()

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", side_effect=[3000.0, 3030.0]):
            # Cycle 1: attach
            self._set_usb_devices([("1-1", "0bda", "2838")])
            st1 = {}
            rf_collector.usb_poll(self.db, st1, seen_sdrs)
            self.assertEqual(st1["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
            self.assertEqual(seen_sdrs, {"0bda:2838"})

            # Cycle 2: detach
            self._set_usb_devices([])
            st2 = {}
            rf_collector.usb_poll(self.db, st2, seen_sdrs)
            self.assertEqual(st2["rtl_sdr"], "STANDBY_NOT_PRESENT")
            self.assertEqual(seen_sdrs, set())

            # Cycle 3: re-attach
            self._set_usb_devices([("1-1", "0bda", "2838")])
            st3 = {}
            rf_collector.usb_poll(self.db, st3, seen_sdrs)
            self.assertEqual(st3["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
            self.assertEqual(seen_sdrs, {"0bda:2838"})

        self.assertEqual(
            self._rtl_events(),
            [
                ("usb", "rtl_sdr_present", "0bda:2838"),
                ("usb", "rtl_sdr_present", "0bda:2838"),
            ],
        )

    def test_partial_detach_prunes_only_absent_device(self):
        seen_sdrs = set()

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", return_value=4000.0):
            # Attach two distinct dongles
            self._set_usb_devices([("1-1", "0bda", "2832"), ("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {}, seen_sdrs)
            self.assertEqual(seen_sdrs, {"0bda:2832", "0bda:2838"})

            # Detach only 0bda:2832
            self._set_usb_devices([("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {}, seen_sdrs)
            self.assertEqual(seen_sdrs, {"0bda:2838"})

            # Re-attach 0bda:2832; only 0bda:2832 should log a new event
            self._set_usb_devices([("1-1", "0bda", "2832"), ("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {}, seen_sdrs)
            self.assertEqual(seen_sdrs, {"0bda:2832", "0bda:2838"})

        self.assertEqual(
            self._rtl_events(),
            [
                ("usb", "rtl_sdr_present", "0bda:2832"),
                ("usb", "rtl_sdr_present", "0bda:2838"),
                ("usb", "rtl_sdr_present", "0bda:2832"),
            ],
        )

    def test_usb_poll_works_without_seen_sdrs_argument(self):
        self._set_usb_devices([("1-1", "0bda", "b838"), ("1-2", "0bda", None)])
        st = {}

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob), \
             mock.patch.object(rf_collector.time, "time", return_value=5000.0):
            rf_collector.usb_poll(self.db, st)

        self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertFalse(any(k.startswith("_sdr_") for k in st))
        self.assertEqual(self._rtl_events(), [("usb", "rtl_sdr_present", "0bda:b838")])

    def test_main_persists_seen_sdrs_and_writes_clean_deck_state_json(self):
        out_path = os.path.join(self.tmpdir, "deck_state.json")
        self._set_usb_devices([("1-1", "0bda", "2838")])

        sleep_calls = 0

        def _fake_sleep(_sec):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 3:
                raise _StopLoop()

        with (
            mock.patch.object(rf_collector, "OUT", out_path),
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "ensure_socks_mount"),
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob),
            mock.patch.object(rf_collector.os.path, "exists", return_value=True),
            mock.patch.object(rf_collector.time, "monotonic", return_value=10.0),
            mock.patch.object(rf_collector.time, "time", return_value=1_750_000_000.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            rf_collector.main()

        # Three poll cycles with the same attached dongle must produce exactly one event
        self.assertEqual(self._rtl_events(), [("usb", "rtl_sdr_present", "0bda:2838")])

        with open(out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertEqual(state["sdcard"], "STANDBY")
        self.assertFalse(any(k.startswith("_sdr_") for k in state))


if __name__ == "__main__":
    unittest.main()
