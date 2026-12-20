#!/usr/bin/env python3
"""Unit tests for RTL-SDR deduplication in deck/rf_collector.py usb_poll()."""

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

import rf_collector  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class TestRfCollectorUsbPoll(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_usb_poll_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.sysfs_usb = os.path.join(self.tmpdir, "usb_devices")
        os.makedirs(self.sysfs_usb, exist_ok=True)

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_lock_path = rf_collector.LOCK_PATH
        self._orig_seen_sdr = set(rf_collector.SEEN_SDR)

        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.LOCK_PATH = os.path.join(self.tmpdir, "run", "rf_collector.lock")
        rf_collector.SEEN_SDR.clear()

        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector.LOCK_PATH = self._orig_lock_path
        rf_collector.SEEN_SDR.clear()
        rf_collector.SEEN_SDR.update(self._orig_seen_sdr)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _set_usb_devices(self, devices):
        """Replace fake sysfs USB devices with a list of (dev_name, vid, pid)."""
        shutil.rmtree(self.sysfs_usb, ignore_errors=True)
        os.makedirs(self.sysfs_usb, exist_ok=True)
        for name, vid, pid in devices:
            dev_dir = os.path.join(self.sysfs_usb, name)
            os.makedirs(dev_dir, exist_ok=True)
            with open(os.path.join(dev_dir, "idVendor"), "w", encoding="utf-8") as fh:
                fh.write(vid + "\n")
            with open(os.path.join(dev_dir, "idProduct"), "w", encoding="utf-8") as fh:
                fh.write(pid + "\n")

    def _fake_glob(self, sdcard_present=False):
        real_glob = rf_collector.glob.glob

        def _glob(pattern):
            if pattern == "/sys/bus/usb/devices/*/idVendor":
                return sorted(real_glob(os.path.join(self.sysfs_usb, "*", "idVendor")))
            if pattern == "/sys/block/mmcblk1":
                return ["/sys/block/mmcblk1"] if sdcard_present else []
            return real_glob(pattern)

        return _glob

    def _rtl_events(self):
        return self.db.execute(
            "SELECT ts, src, kind, data FROM events WHERE kind='rtl_sdr_present' ORDER BY rowid"
        ).fetchall()

    def test_repeated_polls_with_fresh_state_log_once_and_do_not_leak_keys(self):
        self._set_usb_devices([("1-1", "0bda", "2838")])
        times = iter([1000.0, 1015.0, 1030.0])

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob()), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(times)):
            for _ in range(3):
                st = {"ts": "2026-01-01T00:00:00+0000"}
                rf_collector.usb_poll(self.db, st)
                self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
                self.assertEqual(st["sdcard"], "STANDBY")
                self.assertFalse(
                    any(k.startswith("_sdr_") for k in st),
                    f"unexpected _sdr_ key leaked into st: {list(st.keys())}",
                )

        rows = self._rtl_events()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (1000.0, "usb", "rtl_sdr_present", "0bda:2838"))
        self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2838"})

    def test_unplug_and_replug_logs_fresh_event(self):
        times = iter([2000.0, 2030.0])

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob(sdcard_present=True)), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(times)):
            # Cycle 1: attach
            self._set_usb_devices([("1-1", "0bda", "2838")])
            st1 = {}
            rf_collector.usb_poll(self.db, st1)
            self.assertEqual(st1["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
            self.assertEqual(st1["sdcard"], "MOUNTED")
            self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2838"})

            # Cycle 2: unplug
            self._set_usb_devices([])
            st2 = {}
            rf_collector.usb_poll(self.db, st2)
            self.assertEqual(st2["rtl_sdr"], "STANDBY_NOT_PRESENT")
            self.assertEqual(rf_collector.SEEN_SDR, set())

            # Cycle 3: re-plug
            self._set_usb_devices([("1-1", "0bda", "2838")])
            st3 = {}
            rf_collector.usb_poll(self.db, st3)
            self.assertEqual(st3["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
            self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2838"})

        rows = self._rtl_events()
        self.assertEqual(
            rows,
            [
                (2000.0, "usb", "rtl_sdr_present", "0bda:2838"),
                (2030.0, "usb", "rtl_sdr_present", "0bda:2838"),
            ],
        )

    def test_partial_unplug_only_relogs_replugged_device(self):
        times = iter([3000.0, 3030.0])

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob()), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(times)):
            # Both devices attached
            self._set_usb_devices([("1-1", "0bda", "2832"), ("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {})
            self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2832", "0bda:2838"})

            # Unplug only 0bda:2832
            self._set_usb_devices([("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {})
            self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2838"})

            # Re-plug 0bda:2832 while 0bda:2838 stays plugged in
            self._set_usb_devices([("1-1", "0bda", "2832"), ("1-2", "0bda", "2838")])
            rf_collector.usb_poll(self.db, {})
            self.assertEqual(rf_collector.SEEN_SDR, {"0bda:2832", "0bda:2838"})

        rows = self._rtl_events()
        self.assertEqual(
            rows,
            [
                (3000.0, "usb", "rtl_sdr_present", "0bda:2832"),
                (3000.0, "usb", "rtl_sdr_present", "0bda:2838"),
                (3030.0, "usb", "rtl_sdr_present", "0bda:2832"),
            ],
        )

    def test_duplicate_vid_pid_devices_deduplicated_in_single_poll(self):
        self._set_usb_devices([
            ("1-1", "0bda", "2838"),
            ("1-2", "0bda", "2838"),
            ("1-3", "1d6b", "0002"),  # non-RTL-SDR USB hub
        ])

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob()), \
             mock.patch.object(rf_collector.time, "time", return_value=4000.0):
            st = {}
            rf_collector.usb_poll(self.db, st)

        self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertFalse(any(k.startswith("_sdr_") for k in st))
        rows = self._rtl_events()
        self.assertEqual(rows, [(4000.0, "usb", "rtl_sdr_present", "0bda:2838")])

    def test_commit_error_does_not_suppress_event_on_next_poll(self):
        self._set_usb_devices([("1-1", "0bda", "2838")])

        class _FlakyCommitDB:
            def __init__(self, inner):
                self._inner = inner
                self.fail_next_commit = True

            def execute(self, sql, *args):
                return self._inner.execute(sql, *args)

            def commit(self):
                if self.fail_next_commit:
                    self.fail_next_commit = False
                    self._inner.rollback()
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.commit()

        flaky_db = _FlakyCommitDB(self.db)
        custom_seen = set()

        with mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob()), \
             mock.patch.object(rf_collector.time, "time", return_value=5000.0):
            with self.assertRaises(sqlite3.OperationalError):
                rf_collector.usb_poll(flaky_db, {}, seen_sdr=custom_seen)
            # Failed commit must not mark the device as seen
            self.assertEqual(custom_seen, set())
            self.assertEqual(self._rtl_events(), [])

            # Next poll succeeds and records the event
            st = {}
            rf_collector.usb_poll(flaky_db, st, seen_sdr=custom_seen)
            self.assertEqual(custom_seen, {"0bda:2838"})
            self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")

        self.assertEqual(self._rtl_events(), [(5000.0, "usb", "rtl_sdr_present", "0bda:2838")])

    def test_main_loop_writes_clean_deck_state_and_deduplicates_events(self):
        self._set_usb_devices([("1-1", "0bda", "2838")])
        self.db.close()

        cycles_done = 0

        def _fake_sleep(_sec):
            nonlocal cycles_done
            cycles_done += 1
            if cycles_done >= 3:
                raise _StopLoop()

        with mock.patch.object(rf_collector, "ensure_socks_mount"), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "wpa", return_value="OK"), \
             mock.patch.object(rf_collector, "wifi_poll"), \
             mock.patch.object(rf_collector, "lte_poll"), \
             mock.patch.object(rf_collector, "prune_db", return_value=True), \
             mock.patch.object(rf_collector.glob, "glob", side_effect=self._fake_glob()), \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "time", return_value=6000.0), \
             mock.patch.object(rf_collector.time, "monotonic", return_value=100.0), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)

        self.assertEqual(state["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
        self.assertFalse(any(k.startswith("_sdr_") for k in state))

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT src, kind, data FROM events WHERE kind='rtl_sdr_present'"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("usb", "rtl_sdr_present", "0bda:2838")])


if __name__ == "__main__":
    unittest.main()
