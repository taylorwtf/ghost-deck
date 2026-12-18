#!/usr/bin/env python3
"""Unit tests for ACT tab do_action handlers: governor, brightness, and guard_toggle."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestActActions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_act_test_")
        self.token = "test-act-token-0123456789abcdef"

        self.cpu_dir = os.path.join(self.tmpdir, "cpu")
        self.cpu0_gov = os.path.join(self.cpu_dir, "cpu0", "cpufreq", "scaling_governor")
        self.cpu1_gov = os.path.join(self.cpu_dir, "cpu1", "cpufreq", "scaling_governor")
        for p in (self.cpu0_gov, self.cpu1_gov):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("powersave\n")

        self.backlight_dir = os.path.join(self.tmpdir, "lcd-backlight")
        os.makedirs(self.backlight_dir, exist_ok=True)
        self.bright_file = os.path.join(self.backlight_dir, "brightness")
        self.max_bright_file = os.path.join(self.backlight_dir, "max_brightness")
        with open(self.bright_file, "w", encoding="utf-8") as fh:
            fh.write("100\n")
        with open(self.max_bright_file, "w", encoding="utf-8") as fh:
            fh.write("255\n")

        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)

        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_cpu_gov_path = deck_server.CPU_GOV_PATH
        self._orig_cpu_gov_glob = deck_server.CPU_GOV_GLOB
        self._orig_backlight_dir = deck_server.BACKLIGHT_DIR
        self._orig_sent = deck_server.SENT

        deck_server.AUTH_TOKEN = self.token
        deck_server.CPU_GOV_PATH = self.cpu0_gov
        deck_server.CPU_GOV_GLOB = os.path.join(self.cpu_dir, "cpu*", "cpufreq", "scaling_governor")
        deck_server.BACKLIGHT_DIR = self.backlight_dir
        deck_server.SENT = self.sent_dir

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.CPU_GOV_PATH = self._orig_cpu_gov_path
        deck_server.CPU_GOV_GLOB = self._orig_cpu_gov_glob
        deck_server.BACKLIGHT_DIR = self._orig_backlight_dir
        deck_server.SENT = self._orig_sent
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    # ---- governor ----

    def test_governor_omitted_value_cycles_presets(self):
        res1 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["gov"], "interactive")
        self.assertIn("interactive", res1["msg"])
        self.assertEqual(self._read(self.cpu0_gov), "interactive")
        self.assertEqual(self._read(self.cpu1_gov), "interactive")

        res2 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["gov"], "performance")
        self.assertIn("performance", res2["msg"])

        res3 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["gov"], "powersave")
        self.assertIn("powersave", res3["msg"])

    def test_governor_symbolic_cycle(self):
        res = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["gov"], "interactive")
        self.assertIn("interactive", res["msg"])

    def test_governor_missing_sysfs_falls_back_to_powersave(self):
        deck_server.CPU_GOV_PATH = os.path.join(self.tmpdir, "missing_scaling_governor")
        res = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["gov"], "powersave")
        self.assertEqual(self._read(self.cpu0_gov), "powersave")

    def test_governor_unknown_current_falls_back_to_powersave(self):
        with open(self.cpu0_gov, "w", encoding="utf-8") as fh:
            fh.write("schedutil\n")
        res = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["gov"], "powersave")

    def test_governor_explicit_valid_and_invalid(self):
        res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["gov"], "performance")
        self.assertIn("performance", res["msg"])
        self.assertEqual(self._read(self.cpu0_gov), "performance")

        for bad in ("turbo", "", 123, ["powersave"]):
            err = deck_server.do_action({"action": "governor", "value": bad}, auth_token=self.token)
            self.assertFalse(err["ok"])
            self.assertEqual(self._read(self.cpu0_gov), "performance")

    # ---- brightness ----

    def test_brightness_omitted_and_step_advances_and_wraps(self):
        res1 = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["v"], 151)
        self.assertIn("151/255", res1["msg"])
        self.assertEqual(self._read(self.bright_file), "151")

        res2 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["v"], 202)

        res3 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["v"], 253)

        # Near max clamps to max_brightness
        res4 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res4["ok"])
        self.assertEqual(res4["v"], 255)

        # Already at max_brightness wraps back to minimum 10
        res5 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res5["ok"])
        self.assertEqual(res5["v"], 10)
        self.assertIn("10/255", res5["msg"])
        self.assertEqual(self._read(self.bright_file), "10")

    def test_brightness_missing_current_sysfs_falls_back_to_128(self):
        os.remove(self.bright_file)
        res = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["v"], 128)
        self.assertIn("128/255", res["msg"])
        self.assertEqual(self._read(self.bright_file), "128")

    def test_brightness_explicit_valid_clamped_and_invalid(self):
        res_low = deck_server.do_action({"action": "brightness", "value": 2}, auth_token=self.token)
        self.assertTrue(res_low["ok"])
        self.assertEqual(res_low["v"], 10)
        self.assertEqual(self._read(self.bright_file), "10")

        res_high = deck_server.do_action({"action": "brightness", "value": "999"}, auth_token=self.token)
        self.assertTrue(res_high["ok"])
        self.assertEqual(res_high["v"], 255)
        self.assertEqual(self._read(self.bright_file), "255")

        res_mid = deck_server.do_action({"action": "brightness", "value": 180}, auth_token=self.token)
        self.assertTrue(res_mid["ok"])
        self.assertEqual(res_mid["v"], 180)
        self.assertIn("180/255", res_mid["msg"])

        for bad in ("bright", "", True, False, [], {}):
            err = deck_server.do_action({"action": "brightness", "value": bad}, auth_token=self.token)
            self.assertFalse(err["ok"])
            self.assertEqual(self._read(self.bright_file), "180")

    # ---- guard_toggle ----

    def test_guard_toggle_omitted_starts_when_not_running(self):
        with mock.patch.object(deck_server.subprocess, "run") as m_run:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["guard"], "on")
        self.assertIn("ON", res["msg"])
        m_run.assert_called_once_with(["sh", deck_server.GUARD_SCRIPT], start_new_session=True)

    def test_guard_toggle_omitted_and_symbolic_stops_when_running(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")
        live_pid = str(os.getpid())
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write(live_pid)

        with mock.patch.object(deck_server.subprocess, "run") as m_run:
            res = deck_server.do_action({"action": "guard_toggle", "value": "toggle"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["guard"], "off")
        self.assertIn("OFF", res["msg"])
        m_run.assert_called_once_with(["kill", live_pid])
        self.assertEqual(self._read(pidf), "")
        self.assertEqual(self._read(statef), "off 0 now")

        # Next toggle starts it again since pidf is now empty
        with mock.patch.object(deck_server.subprocess, "run") as m_run:
            res2 = deck_server.do_action({"action": "guard_toggle", "value": "toggle"}, auth_token=self.token)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["guard"], "on")
        m_run.assert_called_once_with(["sh", deck_server.GUARD_SCRIPT], start_new_session=True)

    def test_guard_toggle_stale_pid_does_not_kill(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("999999")

        with mock.patch.object(deck_server, "_pid_running", return_value=False), \
             mock.patch.object(deck_server.subprocess, "run") as m_run:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["guard"], "on")
        m_run.assert_called_once_with(["sh", deck_server.GUARD_SCRIPT], start_new_session=True)

    def test_guard_toggle_explicit_on_off_and_invalid(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")
        live_pid = str(os.getpid())

        # Explicit "on" when not running
        with mock.patch.object(deck_server.subprocess, "run") as m_run:
            res_on = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertTrue(res_on["ok"])
        self.assertEqual(res_on["guard"], "on")
        m_run.assert_called_once_with(["sh", deck_server.GUARD_SCRIPT], start_new_session=True)

        # Explicit "off" when running
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write(live_pid)
        with mock.patch.object(deck_server.subprocess, "run") as m_run:
            res_off = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertTrue(res_off["ok"])
        self.assertEqual(res_off["guard"], "off")
        m_run.assert_called_once_with(["kill", live_pid])
        self.assertEqual(self._read(statef), "off 0 now")

        # Explicit "off" with stale PID does not invoke kill
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("999999")
        with mock.patch.object(deck_server, "_pid_running", return_value=False), \
             mock.patch.object(deck_server.subprocess, "run") as m_run:
            res_off2 = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertTrue(res_off2["ok"])
        self.assertEqual(res_off2["guard"], "off")
        m_run.assert_not_called()
        self.assertEqual(self._read(pidf), "")
        self.assertEqual(self._read(statef), "off 0 now")

        # Invalid values
        for bad in ("restart", "", 1, True):
            with mock.patch.object(deck_server.subprocess, "run") as m_run:
                err = deck_server.do_action({"action": "guard_toggle", "value": bad}, auth_token=self.token)
            self.assertFalse(err["ok"])
            m_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
