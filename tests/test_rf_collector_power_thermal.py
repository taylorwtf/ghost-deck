#!/usr/bin/env python3
"""Offline unit tests for power & thermal adaptive scan cadence in deck/rf_collector.py."""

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


class _StopLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class _SysfsFixture:
    """Helper to manage fake battery, USB, and thermal sysfs files in a tempdir."""

    def __init__(self, root):
        self.root = root
        self.cap_path = os.path.join(root, "battery_capacity")
        self.status_path = os.path.join(root, "battery_status")
        self.usb_path = os.path.join(root, "usb_online")
        self.thermal_dir = os.path.join(root, "thermal")
        os.makedirs(self.thermal_dir, exist_ok=True)
        self.thermal_glob = os.path.join(self.thermal_dir, "thermal_zone*")

    def set_battery(self, capacity=None, status=None, usb_online=None):
        for path, val in (
            (self.cap_path, capacity),
            (self.status_path, status),
            (self.usb_path, usb_online),
        ):
            if val is None:
                if os.path.exists(path):
                    os.unlink(path)
            else:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(str(val) + "\n")

    def set_thermal_zones(self, zones):
        """zones: list of (zone_dir_name, type_str, raw_temp_str)."""
        shutil.rmtree(self.thermal_dir, ignore_errors=True)
        os.makedirs(self.thermal_dir, exist_ok=True)
        for name, typ, raw_temp in zones:
            zdir = os.path.join(self.thermal_dir, name)
            os.makedirs(zdir, exist_ok=True)
            if typ is not None:
                with open(os.path.join(zdir, "type"), "w", encoding="utf-8") as fh:
                    fh.write(str(typ) + "\n")
            if raw_temp is not None:
                with open(os.path.join(zdir, "temp"), "w", encoding="utf-8") as fh:
                    fh.write(str(raw_temp) + "\n")

    def env_overrides(self):
        return {
            "DECK_BATTERY_CAPACITY_PATH": self.cap_path,
            "DECK_BATTERY_STATUS_PATH": self.status_path,
            "DECK_USB_ONLINE_PATH": self.usb_path,
            "DECK_THERMAL_GLOB": self.thermal_glob,
        }


class TestThermalAndSysfsReaders(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_power_sysfs_")
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.sysfs = _SysfsFixture(self.tmpdir)

    def test_tb_x704v_thermal_scaling_and_pa_therm_exclusion(self):
        self.sysfs.set_thermal_zones([
            ("thermal_zone0", "tsens_tz_sensor0", "415"),        # 41.5 C (deci-degrees)
            ("thermal_zone1", "xo_therm", "39"),                 # 39.0 C (whole degrees)
            ("thermal_zone2", "xo_therm_buf", "40"),             # 40.0 C (whole degrees)
            ("thermal_zone3", "case_therm", "37"),               # 37.0 C (whole degrees)
            ("thermal_zone4", "pa_therm0", "85000"),             # excluded unconnected sensor
            ("thermal_zone5", "pa_therm1", "85"),                # excluded unconnected sensor
            ("thermal_zone6", "bms", "36200"),                   # 36.2 C (milli-degrees)
            ("thermal_zone7", "pm8953_tz", "120000"),            # 120.0 C (>=90 ignored)
            ("thermal_zone8", "tsens_tz_sensor1", "-50"),        # -5.0 C (<=0 ignored)
            ("thermal_zone9", "tsens_tz_sensor2", "bad_value"),  # non-numeric ignored
        ])
        zones = rf_collector.read_thermal_zones(self.sysfs.thermal_glob)
        by_zone = {z["zone"]: z["c"] for z in zones}
        self.assertEqual(
            by_zone,
            {
                "tsens_tz_sensor0": 41.5,
                "xo_therm": 39.0,
                "xo_therm_buf": 40.0,
                "case_therm": 37.0,
                "bms": 36.2,
            },
        )
        self.assertNotIn("pa_therm0", by_zone)
        self.assertNotIn("pa_therm1", by_zone)

    def test_missing_or_malformed_sysfs_falls_back_to_normal_15s(self):
        # Missing files
        policy = rf_collector.PowerThermalPolicy(
            battery_capacity_path=self.sysfs.cap_path,
            battery_status_path=self.sysfs.status_path,
            usb_online_path=self.sysfs.usb_path,
            thermal_glob=self.sysfs.thermal_glob,
        )
        prof = policy.evaluate()
        self.assertEqual(prof.tier, "normal")
        self.assertEqual(prof.scan_interval_s, 15)
        self.assertTrue(prof.active_scan)
        self.assertTrue(prof.dumpsys_enabled)

        # Malformed / out-of-range files
        self.sysfs.set_battery(capacity="not-a-num", status="???", usb_online="nope")
        self.sysfs.set_thermal_zones([
            ("thermal_zone0", "tsens_tz_sensor0", "NaN"),
            ("thermal_zone1", "pa_therm0", "75"),
        ])
        prof2 = policy.evaluate()
        self.assertEqual(prof2.tier, "normal")
        self.assertEqual(prof2.scan_interval_s, 15)
        self.assertTrue(prof2.active_scan)

        self.sysfs.set_battery(capacity="150", status="Discharging", usb_online="0")
        prof3 = policy.evaluate()
        self.assertEqual(prof3.tier, "normal")
        self.assertEqual(prof3.scan_interval_s, 15)


class TestPowerThermalPolicyTiersAndHysteresis(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_power_policy_")
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.sysfs = _SysfsFixture(self.tmpdir)
        self.policy = rf_collector.PowerThermalPolicy(
            battery_capacity_path=self.sysfs.cap_path,
            battery_status_path=self.sysfs.status_path,
            usb_online_path=self.sysfs.usb_path,
            thermal_glob=self.sysfs.thermal_glob,
        )

    def test_battery_tier_selection_and_hysteresis(self):
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "350")])  # 35.0 C

        # Discharging at 60% -> normal
        self.sysfs.set_battery(capacity=60, status="Discharging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "normal")
        self.assertEqual(p.scan_interval_s, 15)
        self.assertTrue(p.active_scan)

        # Drop to 50% -> battery_saver (60s, dumpsys capped to 120s)
        self.sysfs.set_battery(capacity=50, status="Discharging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "battery_saver")
        self.assertEqual(p.scan_interval_s, 60)
        self.assertTrue(p.active_scan)
        self.assertEqual(p.active_scan_min_interval_s, 60)
        self.assertTrue(p.dumpsys_enabled)
        self.assertEqual(p.dumpsys_min_interval_s, 120)

        # Hysteresis: bounce to 54% stays battery_saver; 55% restores normal
        self.sysfs.set_battery(capacity=54, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "battery_saver")
        self.sysfs.set_battery(capacity=55, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "normal")

        # Drop to 14% -> low_battery (120s, passive-only)
        self.sysfs.set_battery(capacity=14, status="Discharging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "low_battery")
        self.assertEqual(p.scan_interval_s, 120)
        self.assertFalse(p.active_scan)
        self.assertFalse(p.dumpsys_enabled)

        # Hysteresis: bounce to 21% stays low_battery; 22% exits low_battery into battery_saver
        self.sysfs.set_battery(capacity=21, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "low_battery")
        self.sysfs.set_battery(capacity=22, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "battery_saver")

        # Drop to 7% -> critical (300s, passive-only)
        self.sysfs.set_battery(capacity=7, status="Discharging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "critical")
        self.assertEqual(p.scan_interval_s, 300)
        self.assertFalse(p.active_scan)
        self.assertFalse(p.dumpsys_enabled)

        # Hysteresis: 9%, 15%, 21% while discharging all stay critical
        for cap in (9, 15, 21):
            self.sysfs.set_battery(capacity=cap, status="Discharging", usb_online="0")
            self.assertEqual(self.policy.evaluate().tier, "critical")

        # Reaching 22% exits critical (into battery_saver since <=50% discharging)
        self.sysfs.set_battery(capacity=22, status="Discharging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "battery_saver")
        self.assertEqual(p.scan_interval_s, 60)

    def test_charging_and_usb_online_override_battery_but_respect_thermal(self):
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "360")])  # 36.0 C
        # Enter critical at 5% discharging
        self.sysfs.set_battery(capacity=5, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "critical")

        # Charging resumes -> immediately restores normal tier
        self.sysfs.set_battery(capacity=5, status="Charging", usb_online="0")
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "normal")
        self.assertEqual(p.scan_interval_s, 15)
        self.assertTrue(p.active_scan)

        # Enter critical again, then USB online resumes -> immediately restores normal
        self.sysfs.set_battery(capacity=6, status="Discharging", usb_online="0")
        self.assertEqual(self.policy.evaluate().tier, "critical")
        self.sysfs.set_battery(capacity=6, status="Not charging", usb_online="1")
        self.assertEqual(self.policy.evaluate().tier, "normal")

        # Even while charging + USB online, elevated thermal triggers battery_saver (60s)
        self.sysfs.set_battery(capacity=95, status="Charging", usb_online="1")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "460")])  # 46.0 C
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "battery_saver")
        self.assertEqual(p.scan_interval_s, 60)

        # High thermal (>=55 C) triggers high_thermal passive mode (120s) even while charging
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "560")])  # 56.0 C
        p = self.policy.evaluate()
        self.assertEqual(p.tier, "high_thermal")
        self.assertEqual(p.scan_interval_s, 120)
        self.assertFalse(p.active_scan)
        self.assertFalse(p.dumpsys_enabled)

        # Thermal hysteresis: 51 C stays high_thermal; 50 C drops to battery_saver; 42 C restores normal
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "510")])
        self.assertEqual(self.policy.evaluate().tier, "high_thermal")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "500")])
        self.assertEqual(self.policy.evaluate().tier, "battery_saver")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "430")])
        self.assertEqual(self.policy.evaluate().tier, "battery_saver")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "420")])
        self.assertEqual(self.policy.evaluate().tier, "normal")

    def test_environment_overrides_for_paths_and_thresholds(self):
        self.sysfs.set_battery(capacity=65, status="Discharging", usb_online="0")
        self.sysfs.set_thermal_zones([("thermal_zone0", "case_therm", "41")])
        env = self.sysfs.env_overrides()
        env.update({
            "DECK_BATTERY_SAVER_PCT": "70",
            "DECK_SCAN_SAVER_S": "45",
            "DECK_SAVER_DUMPSYS_INTERVAL_S": "90",
            "DECK_THERMAL_CEILING_C": "40.0",
            "DECK_SCAN_LOW_S": "150",
        })
        with mock.patch.dict(os.environ, env):
            pol = rf_collector.PowerThermalPolicy()
            # Thermal ceiling overridden to 40.0 C, case_therm is 41 C -> high_thermal (150s)
            p = pol.evaluate()
            self.assertEqual(p.tier, "high_thermal")
            self.assertEqual(p.scan_interval_s, 150)
            self.assertFalse(p.active_scan)

            # Cool down below restore threshold -> battery_saver (70% threshold, 45s interval)
            self.sysfs.set_thermal_zones([("thermal_zone0", "case_therm", "30")])
            p2 = pol.evaluate()
            self.assertEqual(p2.tier, "battery_saver")
            self.assertEqual(p2.scan_interval_s, 45)
            self.assertEqual(p2.dumpsys_min_interval_s, 90)


class TestWifiPollAndMainLoopThrottling(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_power_loop_")
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.sysfs = _SysfsFixture(self.tmpdir)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_last_dumpsys = rf_collector._LAST_DUMPSYS_TS
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        rf_collector._LAST_DUMPSYS_TS = None
        rf_collector._clear_current_policy()
        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector._LAST_DUMPSYS_TS = self._orig_last_dumpsys
        rf_collector._clear_current_policy()

    def test_wifi_poll_suppresses_dumpsys_in_passive_and_caps_in_battery_saver(self):
        passive = rf_collector.ScanProfile("low_battery", 120, False, None, False, None)
        saver = rf_collector.ScanProfile("battery_saver", 60, True, 60, True, 120)

        # Passive tier: dumpsys_bss must NEVER be called when wpa SCAN_RESULTS fails
        st_passive = {}
        with mock.patch.object(rf_collector, "wifiscan_poll", return_value=False), \
             mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"), \
             mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys:
            rf_collector.wifi_poll(self.db, {}, st_passive, policy=passive, now=1000.0)
        self.assertEqual(m_dumpsys.call_count, 0)
        self.assertEqual(st_passive["wifi"], "STANDBY_PASSIVE")

        # Passive tier still accepts cached wpa("SCAN_RESULTS") without calling dumpsys_bss
        scan_out = "bssid / frequency / signal level / flags / ssid\naa:bb:cc:dd:ee:ff\t2437\t-55\t[WPA2]\tCachedAP\n"
        st_cached = {}
        with mock.patch.object(rf_collector, "wifiscan_poll", return_value=False), \
             mock.patch.object(rf_collector, "wpa", return_value=scan_out), \
             mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys:
            rf_collector.wifi_poll(self.db, {}, st_cached, policy=passive, now=1010.0)
        self.assertEqual(m_dumpsys.call_count, 0)
        self.assertEqual(st_cached["wifi"], "LIVE")
        self.assertEqual(st_cached["wifi_networks"], 1)

        # Battery saver tier: dumpsys_bss capped to one call per 120s
        dumpsys_calls = []

        def _fake_dumpsys():
            dumpsys_calls.append(1)
            return [("11:22:33:44:55:66", 2437, -60, "SaverAP")]

        with mock.patch.object(rf_collector, "wifiscan_poll", return_value=False), \
             mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"), \
             mock.patch.object(rf_collector, "dumpsys_bss", side_effect=_fake_dumpsys):
            st1, st2, st3, st4 = {}, {}, {}, {}
            rf_collector.wifi_poll(self.db, {}, st1, policy=saver, now=2000.0)
            rf_collector.wifi_poll(self.db, {}, st2, policy=saver, now=2060.0)
            rf_collector.wifi_poll(self.db, {}, st3, policy=saver, now=2119.0)
            rf_collector.wifi_poll(self.db, {}, st4, policy=saver, now=2120.0)

        self.assertEqual(len(dumpsys_calls), 2)
        self.assertEqual(st1["wifi"], "LIVE")
        self.assertEqual(st2["wifi"], "STANDBY_THROTTLED")
        self.assertEqual(st3["wifi"], "STANDBY_THROTTLED")
        self.assertEqual(st4["wifi"], "LIVE")

    def test_main_skips_startup_and_loop_active_scan_in_critical_tier(self):
        self.db.close()
        self.sysfs.set_battery(capacity=6, status="Discharging", usb_online="0")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "350")])

        wpa_cmds = []
        sleep_secs = []

        def _fake_wpa(cmd):
            wpa_cmds.append(cmd)
            if cmd == "SCAN_RESULTS":
                return "ERR no socket"
            return "OK"

        def _fake_sleep(sec):
            sleep_secs.append(sec)
            if len(sleep_secs) >= 2:
                raise _StopLoop()

        with mock.patch.dict(os.environ, self.sysfs.env_overrides()), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "wifiscan_poll", return_value=False), \
             mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa), \
             mock.patch.object(rf_collector, "dumpsys_bss") as m_dumpsys, \
             mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})), \
             mock.patch.object(rf_collector, "lte_poll", side_effect=lambda db, st: st.update({"lte": "STANDBY_NO_SIM", "lte_cells": []})), \
             mock.patch.object(rf_collector, "prune_db", return_value=True), \
             mock.patch.object(rf_collector.threading, "Thread") as m_thread, \
             mock.patch.object(rf_collector.time, "time", return_value=5000.0), \
             mock.patch.object(rf_collector.time, "monotonic", return_value=100.0), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        # Startup SCAN thread must be skipped in critical tier
        self.assertEqual(m_thread.call_count, 0)
        # Zero active wpa("SCAN") calls and zero dumpsys_bss calls
        self.assertNotIn("SCAN", wpa_cmds)
        self.assertEqual(m_dumpsys.call_count, 0)
        self.assertEqual(sleep_secs, [300.0, 300.0])

        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["power_tier"], "critical")
        self.assertEqual(state["scan_interval_s"], 300)
        self.assertFalse(state["active_scan"])
        self.assertEqual(state["lte"], "STANDBY_NO_SIM")
        self.assertEqual(state["rtl_sdr"], "STANDBY_NOT_PRESENT")

    def test_main_rate_limits_active_scan_in_battery_saver_and_publishes_state(self):
        self.db.close()
        self.sysfs.set_battery(capacity=35, status="Discharging", usb_online="0")
        self.sysfs.set_thermal_zones([("thermal_zone0", "tsens_tz_sensor0", "350")])

        wpa_cmds = []
        sleep_secs = []
        # 3 loop iterations: t0=1000, t0=1030 (within 60s -> skip SCAN), t0=1060 (>=60s -> run SCAN)
        wall_times = iter([1000.0, 1000.0, 1030.0, 1030.0, 1060.0, 1060.0])

        def _fake_wpa(cmd):
            wpa_cmds.append(cmd)
            return "OK"

        def _fake_sleep(sec):
            sleep_secs.append(sec)
            if len(sleep_secs) >= 3:
                raise _StopLoop()

        with mock.patch.dict(os.environ, self.sysfs.env_overrides()), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "wifi_poll", side_effect=lambda db, oui, st: st.update({"wifi": "LIVE"})), \
             mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})), \
             mock.patch.object(rf_collector, "lte_poll", side_effect=lambda db, st: st.update({"lte": "DIAG_SIB_LIVE", "lte_cells": []})), \
             mock.patch.object(rf_collector, "prune_db", return_value=True), \
             mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa), \
             mock.patch.object(rf_collector.threading, "Thread") as m_thread, \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(wall_times)), \
             mock.patch.object(rf_collector.time, "monotonic", return_value=100.0), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        # Startup thread allowed in battery_saver (active_scan=True)
        self.assertEqual(m_thread.call_count, 1)
        # Loop active SCAN fired at t=1000 and t=1060, skipped at t=1030
        self.assertEqual(wpa_cmds.count("SCAN"), 2)
        self.assertEqual(sleep_secs, [60.0, 60.0, 60.0])

        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["power_tier"], "battery_saver")
        self.assertEqual(state["scan_interval_s"], 60)
        self.assertTrue(state["active_scan"])


if __name__ == "__main__":
    unittest.main()
