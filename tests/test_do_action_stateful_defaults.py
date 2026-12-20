#!/usr/bin/env python3
"""Unit and HTTP integration tests for stateful defaults in deck_server.do_action()."""

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestDoActionStatefulDefaults(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_action_test_")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.actlog_file = os.path.join(self.tmpdir, "actlog.jsonl")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)

        # Fake sysfs CPU governors (2 cores)
        self.cpu0_gov = os.path.join(self.tmpdir, "cpu0_scaling_governor")
        self.cpu1_gov = os.path.join(self.tmpdir, "cpu1_scaling_governor")
        with open(self.cpu0_gov, "w") as f:
            f.write("powersave")
        with open(self.cpu1_gov, "w") as f:
            f.write("powersave")

        # Fake sysfs backlight
        self.brightness_path = os.path.join(self.tmpdir, "brightness")
        self.max_brightness_path = os.path.join(self.tmpdir, "max_brightness")
        with open(self.brightness_path, "w") as f:
            f.write("200")
        with open(self.max_brightness_path, "w") as f:
            f.write("255")

        self.guard_script = os.path.join(self.tmpdir, "guard.sh")

        self._saved = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
            "SENT": deck_server.SENT,
            "GOVERNOR_CPU0_PATH": deck_server.GOVERNOR_CPU0_PATH,
            "GOVERNOR_GLOB": deck_server.GOVERNOR_GLOB,
            "BRIGHTNESS_PATH": deck_server.BRIGHTNESS_PATH,
            "MAX_BRIGHTNESS_PATH": deck_server.MAX_BRIGHTNESS_PATH,
            "GUARD_SCRIPT": deck_server.GUARD_SCRIPT,
        }

        deck_server.DECK_TOKEN_FILE = self.token_file
        self.token = deck_server.init_auth_token(bind_host="127.0.0.1")
        deck_server.ACTLOG_JSONL = self.actlog_file
        deck_server.SENT = self.sent_dir
        deck_server.GOVERNOR_CPU0_PATH = self.cpu0_gov
        deck_server.GOVERNOR_GLOB = os.path.join(self.tmpdir, "cpu*_scaling_governor")
        deck_server.BRIGHTNESS_PATH = self.brightness_path
        deck_server.MAX_BRIGHTNESS_PATH = self.max_brightness_path
        deck_server.GUARD_SCRIPT = self.guard_script

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- Governor tests ---

    def test_governor_valueless_cycles_presets(self):
        r1 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(r1["ok"], True)
        self.assertEqual(r1["gov"], "interactive")
        self.assertIn("interactive", r1["msg"])
        self.assertEqual(deck_server.rd(self.cpu0_gov), "interactive")
        self.assertEqual(deck_server.rd(self.cpu1_gov), "interactive")

        r2 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(r2["ok"], True)
        self.assertEqual(r2["gov"], "performance")
        self.assertIn("performance", r2["msg"])
        self.assertEqual(deck_server.rd(self.cpu0_gov), "performance")
        self.assertEqual(deck_server.rd(self.cpu1_gov), "performance")

        r3 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(r3["ok"], True)
        self.assertEqual(r3["gov"], "powersave")
        self.assertIn("powersave", r3["msg"])
        self.assertEqual(deck_server.rd(self.cpu0_gov), "powersave")
        self.assertEqual(deck_server.rd(self.cpu1_gov), "powersave")

    def test_governor_unknown_current_starts_at_powersave(self):
        with open(self.cpu0_gov, "w") as f:
            f.write("schedutil")
        res = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(res["ok"], True)
        self.assertEqual(res["gov"], "powersave")
        self.assertEqual(deck_server.rd(self.cpu0_gov), "powersave")

    def test_governor_explicit_valid_and_invalid(self):
        res_ok = deck_server.do_action(
            {"action": "governor", "value": "performance"},
            auth_token=self.token,
        )
        self.assertEqual(res_ok["ok"], True)
        self.assertEqual(res_ok["gov"], "performance")
        self.assertTrue(res_ok.get("msg"))
        self.assertEqual(deck_server.rd(self.cpu0_gov), "performance")

        for bad in ("invalid", "", 123, ["performance"]):
            res_bad = deck_server.do_action(
                {"action": "governor", "value": bad},
                auth_token=self.token,
            )
            self.assertEqual(res_bad, {"ok": False, "err": "invalid_governor"})

    def test_governor_missing_sysfs_returns_error_without_raising(self):
        deck_server.GOVERNOR_GLOB = os.path.join(self.tmpdir, "nonexistent_*")
        deck_server.GOVERNOR_CPU0_PATH = os.path.join(self.tmpdir, "nonexistent_cpu0")
        res = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(res["ok"], False)
        self.assertTrue(res.get("err"))

    # --- Brightness tests ---

    def test_brightness_valueless_steps_from_200_to_255_then_wraps(self):
        r1 = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertEqual(r1["ok"], True)
        self.assertEqual(r1["v"], 255)
        self.assertIn("255/255", r1["msg"])
        self.assertEqual(deck_server.rd(self.brightness_path), "255")

        r2 = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertEqual(r2["ok"], True)
        self.assertEqual(r2["v"], 51)
        self.assertIn("51/255", r2["msg"])
        self.assertEqual(deck_server.rd(self.brightness_path), "51")

        # Continue stepping 51 -> 102 -> 153 -> 204 -> 255
        expected = [102, 153, 204, 255, 51]
        for exp in expected:
            r = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
            self.assertEqual(r["ok"], True)
            self.assertEqual(r["v"], exp)
            self.assertEqual(deck_server.rd(self.brightness_path), str(exp))

    def test_brightness_explicit_values_and_clamping(self):
        r_mid = deck_server.do_action(
            {"action": "brightness", "value": 140},
            auth_token=self.token,
        )
        self.assertEqual(r_mid["ok"], True)
        self.assertEqual(r_mid["v"], 140)
        self.assertIn("140/255", r_mid["msg"])

        r_low = deck_server.do_action(
            {"action": "brightness", "value": 2},
            auth_token=self.token,
        )
        self.assertEqual(r_low["ok"], True)
        self.assertEqual(r_low["v"], 10)

        r_high = deck_server.do_action(
            {"action": "brightness", "value": 999},
            auth_token=self.token,
        )
        self.assertEqual(r_high["ok"], True)
        self.assertEqual(r_high["v"], 255)

        for bad in ("abc", "", True, {"x": 1}):
            r_bad = deck_server.do_action(
                {"action": "brightness", "value": bad},
                auth_token=self.token,
            )
            self.assertEqual(r_bad["ok"], False)
            self.assertEqual(r_bad["err"], "invalid_brightness")

    def test_brightness_unreadable_and_missing_sysfs(self):
        # Unreadable brightness and max_brightness values recover to floor without crashing
        with open(self.brightness_path, "w") as f:
            f.write("not-a-number")
        with open(self.max_brightness_path, "w") as f:
            f.write("garbage")
        r = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertEqual(r["ok"], True)
        self.assertEqual(r["v"], 51)
        self.assertEqual(deck_server.rd(self.brightness_path), "51")

        # Missing sysfs path returns error instead of creating file or raising
        deck_server.BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_brightness")
        r_miss = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertEqual(r_miss["ok"], False)
        self.assertTrue(r_miss.get("err"))
        self.assertFalse(os.path.exists(deck_server.BRIGHTNESS_PATH))

    # --- Guard toggle tests ---

    def test_guard_toggle_valueless_stops_live_then_starts(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")
        with open(pidf, "w") as f:
            f.write("4242")

        with mock.patch.object(deck_server.os, "kill") as m_kill, \
             mock.patch.object(
                 deck_server.subprocess,
                 "run",
                 return_value=subprocess.CompletedProcess(args=[], returncode=0),
             ) as m_run:
            # First call: PID 4242 is alive -> stop daemon
            m_kill.return_value = None
            r1 = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(r1["ok"], True)
            self.assertEqual(r1["state"], "off")
            self.assertEqual(r1["msg"], "guard OFF")
            m_kill.assert_called_once_with(4242, 0)
            m_run.assert_called_once_with(["kill", "4242"])
            self.assertEqual(deck_server.rd(pidf), "")
            self.assertEqual(deck_server.rd(statef), "off 0 now")

            # Second call: PID file is empty -> start guard.sh
            m_run.reset_mock()
            r2 = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(r2["ok"], True)
            self.assertEqual(r2["state"], "on")
            self.assertEqual(r2["msg"], "guard ON")
            m_run.assert_called_once_with(["sh", self.guard_script], start_new_session=True)

    def test_guard_toggle_stale_pid_starts_guard(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        with open(pidf, "w") as f:
            f.write("999999")

        with mock.patch.object(deck_server.os, "kill", side_effect=ProcessLookupError) as m_kill, \
             mock.patch.object(
                 deck_server.subprocess,
                 "run",
                 return_value=subprocess.CompletedProcess(args=[], returncode=0),
             ) as m_run:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(res["ok"], True)
            self.assertEqual(res["state"], "on")
            self.assertEqual(res["msg"], "guard ON")
            m_kill.assert_called_once_with(999999, 0)
            m_run.assert_called_once_with(["sh", self.guard_script], start_new_session=True)
            self.assertEqual(deck_server.rd(pidf), "")

    def test_guard_toggle_explicit_on_off_and_invalid(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")
        with open(pidf, "w") as f:
            f.write("4242")

        with mock.patch.object(deck_server.os, "kill", return_value=None), \
             mock.patch.object(
                 deck_server.subprocess,
                 "run",
                 return_value=subprocess.CompletedProcess(args=[], returncode=0),
             ) as m_run:
            # Explicit "on" while already alive does not spawn duplicate
            r_on = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"},
                auth_token=self.token,
            )
            self.assertEqual(r_on["ok"], True)
            self.assertEqual(r_on["state"], "on")
            self.assertEqual(r_on["msg"], "guard ON")
            m_run.assert_not_called()

            # Explicit "off" stops live daemon
            r_off = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"},
                auth_token=self.token,
            )
            self.assertEqual(r_off["ok"], True)
            self.assertEqual(r_off["state"], "off")
            self.assertEqual(r_off["msg"], "guard OFF")
            m_run.assert_called_once_with(["kill", "4242"])
            self.assertEqual(deck_server.rd(statef), "off 0 now")

            # Explicit "off" when already stopped succeeds cleanly
            m_run.reset_mock()
            r_off2 = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"},
                auth_token=self.token,
            )
            self.assertEqual(r_off2["ok"], True)
            self.assertEqual(r_off2["state"], "off")
            m_run.assert_not_called()

            # Explicit invalid value
            r_bad = deck_server.do_action(
                {"action": "guard_toggle", "value": "toggle"},
                auth_token=self.token,
            )
            self.assertEqual(r_bad["ok"], False)
            self.assertEqual(r_bad["err"], "invalid_guard_value")

    def test_guard_toggle_start_failure_returns_err(self):
        with mock.patch.object(
            deck_server.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=127),
        ):
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(res["ok"], False)
            self.assertIn("guard_start_failed", res["err"])

    # --- HTTP POST /api/action integration ---

    def test_post_api_action_logs_receipts_and_returns_msg(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def post_action(payload):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                body = json.dumps(payload).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/action",
                    body=body,
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Authorization": f"Bearer {self.token}",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                    },
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            st1, d1 = post_action({"action": "governor"})
            self.assertEqual(st1, 200)
            self.assertEqual(d1["ok"], True)
            self.assertEqual(d1["gov"], "interactive")
            self.assertTrue(d1.get("msg"))

            st2, d2 = post_action({"action": "brightness"})
            self.assertEqual(st2, 200)
            self.assertEqual(d2["ok"], True)
            self.assertEqual(d2["v"], 255)
            self.assertTrue(d2.get("msg"))

            st3, d3 = post_action({"action": "governor", "value": "invalid"})
            self.assertEqual(st3, 200)
            self.assertEqual(d3, {"ok": False, "err": "invalid_governor"})

            with open(self.actlog_file) as f:
                rows = [json.loads(line) for line in f if line.strip()]
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["result"]["ok"], True)
            self.assertEqual(rows[1]["result"]["v"], 255)
            self.assertEqual(rows[2]["result"]["err"], "invalid_governor")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
