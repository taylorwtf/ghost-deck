#!/usr/bin/env python3
"""Unit tests for low-battery passive Wi-Fi scan gating in deck/rf_collector.py."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402


class _StopMainLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class TestRfCollectorBatteryCapacityAndHysteresis(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_battery_gate_")
        self.cap_path = os.path.join(self.tmpdir, "capacity")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_cap(self, text):
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_read_battery_capacity_valid_values_and_env_override(self):
        for raw, expected in (("0\n", 0), ("14", 14), (" 15 \n", 15), ("22\n", 22), ("100\n", 100)):
            self._write_cap(raw)
            self.assertEqual(rf_collector.read_battery_capacity(self.cap_path), expected)

        self._write_cap("42\n")
        with mock.patch.dict(os.environ, {"DECK_BATTERY_CAPACITY_PATH": self.cap_path}):
            self.assertEqual(rf_collector.read_battery_capacity(), 42)

    def test_read_battery_capacity_missing_or_malformed_returns_none(self):
        missing = os.path.join(self.tmpdir, "does_not_exist")
        self.assertIsNone(rf_collector.read_battery_capacity(missing))
        self.assertIsNone(rf_collector.read_battery_capacity(""))

        for bad in ("", "   \n", "abc", "-1", "101", "14.5", "²"):
            self._write_cap(bad)
            self.assertIsNone(
                rf_collector.read_battery_capacity(self.cap_path),
                "expected None for %r" % (bad,),
            )

    def test_hysteresis_enters_below_15_holds_until_21_and_exits_at_22(self):
        # Start active at 50% and boundary 15%
        self._write_cap("50\n")
        passive = rf_collector.evaluate_low_battery_passive(False, path=self.cap_path)
        self.assertFalse(passive)

        self._write_cap("15\n")
        passive = rf_collector.evaluate_low_battery_passive(passive, path=self.cap_path)
        self.assertFalse(passive)

        # Drop below 15% -> enter passive mode
        self._write_cap("14\n")
        passive = rf_collector.evaluate_low_battery_passive(passive, path=self.cap_path)
        self.assertTrue(passive)

        # Hysteresis band 15..21 stays passive
        for pct in ("15\n", "18\n", "21\n"):
            self._write_cap(pct)
            passive = rf_collector.evaluate_low_battery_passive(passive, path=self.cap_path)
            self.assertTrue(passive, "expected passive to hold at %s" % pct.strip())

        # Reach 22% -> restore active mode
        self._write_cap("22\n")
        passive = rf_collector.evaluate_low_battery_passive(passive, path=self.cap_path)
        self.assertFalse(passive)

        # Drop back to 18% while active -> stays active
        self._write_cap("18\n")
        passive = rf_collector.evaluate_low_battery_passive(passive, path=self.cap_path)
        self.assertFalse(passive)

    def test_missing_or_malformed_capacity_fails_safe_to_active_mode(self):
        missing = os.path.join(self.tmpdir, "missing")
        self.assertFalse(rf_collector.evaluate_low_battery_passive(False, path=missing))
        self.assertFalse(rf_collector.evaluate_low_battery_passive(True, path=missing))

        self._write_cap("not-a-number\n")
        self.assertFalse(rf_collector.evaluate_low_battery_passive(False, path=self.cap_path))
        self.assertFalse(rf_collector.evaluate_low_battery_passive(True, path=self.cap_path))


class TestRfCollectorPassiveWifiPollAndMainLoop(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_battery_main_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.cap_path = os.path.join(self.tmpdir, "capacity")
        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_cap(self, text):
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_wifi_poll_skips_dumpsys_bss_in_passive_mode(self):
        st = {"wifi_scan_mode": rf_collector.WIFI_SCAN_MODE_PASSIVE}
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value="ERR no wpa socket") as m_wpa,
            mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys,
        ):
            rf_collector.wifi_poll(self.db, {}, st)

        m_wpa.assert_called_once_with("SCAN_RESULTS")
        m_dumpsys.assert_not_called()
        self.assertEqual(st["wifi"], "STANDBY_CTRL_ERR no wpa socket")

    def test_wifi_poll_still_accepts_cached_scan_results_in_passive_mode(self):
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:ff\t5180\t-58\t[WPA2-PSK-CCMP][ESS]\tPassiveNet\n"
        )
        st = {"wifi_scan_mode": rf_collector.WIFI_SCAN_MODE_PASSIVE}
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value=scan_out),
            mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys,
        ):
            rf_collector.wifi_poll(self.db, {}, st)

        m_dumpsys.assert_not_called()
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)

    def test_main_startup_below_15_skips_initial_and_loop_scan_and_sleeps_120s(self):
        self._write_cap("12\n")
        wpa_calls = []
        sleep_calls = []
        threads_started = []

        def _fake_wpa(cmd):
            wpa_calls.append(cmd)
            return "ERR no wpa socket"

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            raise _StopMainLoop()

        class _RecordingThread:
            def __init__(self, target=None, daemon=None):
                self._target = target
                self._daemon = daemon

            def start(self):
                threads_started.append(self._target)
                if self._target:
                    self._target()

        with (
            mock.patch.dict(os.environ, {"DECK_BATTERY_CAPACITY_PATH": self.cap_path}),
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa),
            mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys,
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.threading, "Thread", side_effect=_RecordingThread),
            mock.patch.object(rf_collector.time, "monotonic", return_value=100.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(threads_started, [], "startup SCAN thread must not launch below 15%")
        self.assertNotIn("SCAN", wpa_calls)
        self.assertEqual(wpa_calls, ["SCAN_RESULTS"])
        m_dumpsys.assert_not_called()
        self.assertEqual(sleep_calls, [120])

        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi_scan_mode"], "passive_low_battery")

    def test_main_hysteresis_lifecycle_active_passive_hold_restore(self):
        # Cycle 0 (startup + iter 1): 50% -> active, 15s, wpa("SCAN") called
        # Cycle 1 (iter 2): 14% -> passive, 120s, wpa("SCAN") & dumpsys_bss skipped
        # Cycle 2 (iter 3): 21% -> stays passive (hysteresis), 120s
        # Cycle 3 (iter 4): 22% -> restores active, 15s, wpa("SCAN") called
        self._write_cap("50\n")
        next_caps = ["14\n", "21\n", "22\n"]
        sleep_calls = []
        recorded_states = []
        per_cycle_wpa = []
        current_wpa = []
        dumpsys_calls = []

        def _fake_wpa(cmd):
            current_wpa.append(cmd)
            return "ERR no wpa socket"

        def _fake_dumpsys():
            dumpsys_calls.append(len(sleep_calls))
            return []

        def _fake_sleep(sec):
            sleep_calls.append(sec)
            per_cycle_wpa.append(list(current_wpa))
            current_wpa.clear()
            with open(self.out_path, "r", encoding="utf-8") as fh:
                recorded_states.append(json.load(fh))
            if next_caps:
                self._write_cap(next_caps.pop(0))
            else:
                raise _StopMainLoop()

        class _SyncThread:
            def __init__(self, target=None, daemon=None):
                self._target = target

            def start(self):
                if self._target:
                    self._target()

        with (
            mock.patch.dict(os.environ, {"DECK_BATTERY_CAPACITY_PATH": self.cap_path}),
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa),
            mock.patch.object(rf_collector, "dumpsys_bss", side_effect=_fake_dumpsys),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.threading, "Thread", side_effect=_SyncThread),
            mock.patch.object(rf_collector.time, "monotonic", return_value=100.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(_StopMainLoop):
                rf_collector.main()

        self.assertEqual(sleep_calls, [15, 120, 120, 15])
        self.assertEqual(
            [s["wifi_scan_mode"] for s in recorded_states],
            ["active", "passive_low_battery", "passive_low_battery", "active"],
        )
        # Cycle 0 (50%): startup SCAN + SCAN_RESULTS + end-of-loop SCAN
        self.assertIn("SCAN", per_cycle_wpa[0])
        # Cycle 1 (14%) and Cycle 2 (21%): SCAN suppressed, only SCAN_RESULTS
        self.assertEqual(per_cycle_wpa[1], ["SCAN_RESULTS"])
        self.assertEqual(per_cycle_wpa[2], ["SCAN_RESULTS"])
        # Cycle 3 (22%): SCAN restored
        self.assertEqual(per_cycle_wpa[3], ["SCAN_RESULTS", "SCAN"])
        # dumpsys_bss only called on active cycles 0 and 3, never on passive cycles 1 and 2
        self.assertEqual(dumpsys_calls, [0, 3])

    def test_main_missing_or_malformed_capacity_keeps_15s_active_loop(self):
        for path_setup in (
            os.path.join(self.tmpdir, "missing_capacity"),
            self.cap_path,
        ):
            if path_setup == self.cap_path:
                self._write_cap("corrupt\n")
            wpa_calls = []
            sleep_calls = []

            def _fake_wpa(cmd):
                wpa_calls.append(cmd)
                return "ERR no wpa socket"

            def _fake_sleep(sec):
                sleep_calls.append(sec)
                raise _StopMainLoop()

            class _SyncThread:
                def __init__(self, target=None, daemon=None):
                    self._target = target

                def start(self):
                    if self._target:
                        self._target()

            with (
                mock.patch.dict(os.environ, {"DECK_BATTERY_CAPACITY_PATH": path_setup}),
                mock.patch.object(rf_collector, "db_init", return_value=self.db),
                mock.patch.object(rf_collector, "load_oui", return_value={}),
                mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
                mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa),
                mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]) as m_dumpsys,
                mock.patch.object(rf_collector, "usb_poll"),
                mock.patch.object(rf_collector, "lte_poll"),
                mock.patch.object(rf_collector, "prune_db", return_value=True),
                mock.patch.object(rf_collector.threading, "Thread", side_effect=_SyncThread),
                mock.patch.object(rf_collector.time, "monotonic", return_value=100.0),
                mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
            ):
                with self.assertRaises(_StopMainLoop):
                    rf_collector.main()

            self.assertEqual(sleep_calls, [15])
            self.assertEqual(wpa_calls.count("SCAN"), 2)
            m_dumpsys.assert_called_once()
            with open(self.out_path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            self.assertEqual(state["wifi_scan_mode"], "active")


if __name__ == "__main__":
    unittest.main()
