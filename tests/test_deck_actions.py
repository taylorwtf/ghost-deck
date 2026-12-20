#!/usr/bin/env python3
"""Unit and HTTP integration tests for server-side hardware state transitions and honest selfpull reporting."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _unused_local_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeSelfpullHandler(BaseHTTPRequestHandler):
    files = {}

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        name = self.path.lstrip("/")
        if name in self.files:
            payload = self.files[name]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")


class TestDeckActions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_actions_test_")
        self.token = "test-actions-token-0123456789abcdef"

        # Fake sysfs CPU governors (4 cores)
        self.cpu_paths = []
        for idx in range(4):
            cdir = os.path.join(self.tmpdir, "sys", f"cpu{idx}", "cpufreq")
            os.makedirs(cdir, exist_ok=True)
            gov_path = os.path.join(cdir, "scaling_governor")
            with open(gov_path, "w", encoding="ascii") as fh:
                fh.write("powersave\n")
            self.cpu_paths.append(gov_path)

        # Fake sysfs lcd-backlight
        self.led_dir = os.path.join(self.tmpdir, "sys", "lcd-backlight")
        os.makedirs(self.led_dir, exist_ok=True)
        self.bri_path = os.path.join(self.led_dir, "brightness")
        self.max_bri_path = os.path.join(self.led_dir, "max_brightness")
        with open(self.bri_path, "w", encoding="ascii") as fh:
            fh.write("100\n")
        with open(self.max_bri_path, "w", encoding="ascii") as fh:
            fh.write("255\n")

        # Fake SENT directory and guard script
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.guard_script = os.path.join(self.tmpdir, "guard.sh")
        with open(self.guard_script, "w", encoding="ascii") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(self.guard_script, 0o755)

        # Fake selfpull destination
        self.pull_dest = os.path.join(self.tmpdir, "pull_dest")
        os.makedirs(self.pull_dest, exist_ok=True)

        # Fake actlog
        self.actlog_path = os.path.join(self.tmpdir, "actlog.jsonl")

        # Save originals
        self._orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "CPU0_GOVERNOR_PATH": deck_server.CPU0_GOVERNOR_PATH,
            "CPU_GOVERNOR_GLOB": deck_server.CPU_GOVERNOR_GLOB,
            "BACKLIGHT_BRIGHTNESS_PATH": deck_server.BACKLIGHT_BRIGHTNESS_PATH,
            "BACKLIGHT_MAX_BRIGHTNESS_PATH": deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH,
            "SENT": deck_server.SENT,
            "GUARD_SCRIPT": deck_server.GUARD_SCRIPT,
            "SELFPULL_BASE_URL": deck_server.SELFPULL_BASE_URL,
            "SELFPULL_DEST_DIR": deck_server.SELFPULL_DEST_DIR,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
        }

        deck_server.AUTH_TOKEN = self.token
        deck_server.CPU0_GOVERNOR_PATH = self.cpu_paths[0]
        deck_server.CPU_GOVERNOR_GLOB = os.path.join(
            self.tmpdir, "sys", "cpu*", "cpufreq", "scaling_governor"
        )
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = self.bri_path
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = self.max_bri_path
        deck_server.SENT = self.sent_dir
        deck_server.GUARD_SCRIPT = self.guard_script
        deck_server.SELFPULL_DEST_DIR = self.pull_dest
        deck_server.ACTLOG_JSONL = self.actlog_path

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    # --- Governor tests ---

    def test_governor_relative_cycle_all_cores(self):
        expected = ["interactive", "performance", "powersave", "interactive"]
        for want in expected:
            res = deck_server.do_action({"action": "governor"}, auth_token=self.token)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["gov"], want)
            self.assertIn(want, res["msg"])
            for p in self.cpu_paths:
                self.assertEqual(self._read(p), want)

    def test_governor_explicit_cycle_keyword_and_unknown_current(self):
        with open(self.cpu_paths[0], "w", encoding="ascii") as fh:
            fh.write("schedutil\n")
        res = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["gov"], "powersave")
        self.assertIn("powersave", res["msg"])

    def test_governor_explicit_value_and_invalid_rejection(self):
        res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["gov"], "performance")
        for p in self.cpu_paths:
            self.assertEqual(self._read(p), "performance")

        bad = deck_server.do_action({"action": "governor", "value": "overclock"}, auth_token=self.token)
        self.assertFalse(bad["ok"])
        self.assertIn("err", bad)
        self.assertIn("msg", bad)
        self.assertEqual(self._read(self.cpu_paths[0]), "performance")

    def test_governor_sysfs_errors_return_ok_false(self):
        deck_server.CPU0_GOVERNOR_PATH = os.path.join(self.tmpdir, "missing", "scaling_governor")
        res = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("err"))
        self.assertTrue(res.get("msg"))

        deck_server.CPU0_GOVERNOR_PATH = self.cpu_paths[0]
        deck_server.CPU_GOVERNOR_GLOB = os.path.join(self.tmpdir, "no_cpus_*")
        res2 = deck_server.do_action({"action": "governor", "value": "powersave"}, auth_token=self.token)
        self.assertFalse(res2["ok"])
        self.assertTrue(res2.get("err"))

        deck_server.CPU_GOVERNOR_GLOB = os.path.join(
            self.tmpdir, "sys", "cpu*", "cpufreq", "scaling_governor"
        )
        orig_open = open

        def fail_write(path, mode="r", *args, **kwargs):
            if "w" in mode and path.endswith("scaling_governor"):
                raise PermissionError("read-only sysfs")
            return orig_open(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fail_write):
            res3 = deck_server.do_action({"action": "governor", "value": "interactive"}, auth_token=self.token)
        self.assertFalse(res3["ok"])
        self.assertIn("read-only sysfs", res3["err"])
        self.assertTrue(res3.get("msg"))

    # --- Brightness tests ---

    def test_brightness_step_increments_and_wraps_to_visible_floor(self):
        # Start at 100, max 255 -> step is 51, floor is 26
        seen = []
        for _ in range(5):
            res = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
            self.assertTrue(res["ok"], res)
            self.assertIn("msg", res)
            self.assertEqual(int(self._read(self.bri_path)), res["v"])
            seen.append(res["v"])
        # 100 -> 151 -> 202 -> 253 -> 255 -> 26 (wraps after reaching max)
        self.assertEqual(seen, [151, 202, 253, 255, 26])
        self.assertGreaterEqual(seen[-1], 10)
        self.assertLess(seen[-1], 255)

    def test_brightness_step_keyword(self):
        with open(self.bri_path, "w", encoding="ascii") as fh:
            fh.write("255\n")
        res = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["v"], 26)
        self.assertIn("26/255", res["msg"])

    def test_brightness_explicit_value_clamping_and_validation(self):
        res_low = deck_server.do_action({"action": "brightness", "value": 0}, auth_token=self.token)
        self.assertTrue(res_low["ok"])
        self.assertEqual(res_low["v"], 10)
        self.assertEqual(self._read(self.bri_path), "10")

        res_high = deck_server.do_action({"action": "brightness", "value": 999}, auth_token=self.token)
        self.assertTrue(res_high["ok"])
        self.assertEqual(res_high["v"], 255)
        self.assertEqual(self._read(self.bri_path), "255")

        res_mid = deck_server.do_action({"action": "brightness", "value": "180"}, auth_token=self.token)
        self.assertTrue(res_mid["ok"])
        self.assertEqual(res_mid["v"], 180)

        res_bad = deck_server.do_action({"action": "brightness", "value": "bright"}, auth_token=self.token)
        self.assertFalse(res_bad["ok"])
        self.assertTrue(res_bad.get("err"))
        self.assertTrue(res_bad.get("msg"))

        res_bool = deck_server.do_action({"action": "brightness", "value": True}, auth_token=self.token)
        self.assertFalse(res_bool["ok"])
        self.assertTrue(res_bool.get("err"))

    def test_brightness_sysfs_errors_return_ok_false(self):
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_bri")
        res = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("err"))
        self.assertTrue(res.get("msg"))

        deck_server.BACKLIGHT_BRIGHTNESS_PATH = self.bri_path
        orig_open = open

        def fail_bri_write(path, mode="r", *args, **kwargs):
            if "w" in mode and path == self.bri_path:
                raise OSError("backlight busy")
            return orig_open(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fail_bri_write):
            res2 = deck_server.do_action({"action": "brightness", "value": 150}, auth_token=self.token)
        self.assertFalse(res2["ok"])
        self.assertIn("backlight busy", res2["err"])

    # --- Guard toggle tests ---

    def test_guard_toggle_stops_running_daemon_and_starts_when_stopped(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")

        # 1. Start a real sleep subprocess to simulate an active guard daemon
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            with open(pidf, "w", encoding="ascii") as fh:
                fh.write(f"{sleeper.pid}\n")

            res_off = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            sleeper.wait(timeout=5)
            self.assertTrue(res_off["ok"], res_off)
            self.assertEqual(res_off["guard"], "off")
            self.assertEqual(res_off["msg"], "guard OFF")
            self.assertEqual(self._read(pidf), "")
            self.assertEqual(self._read(statef), "off 0 now")
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
                sleeper.wait(timeout=5)

        # 2. Now pidf is empty (daemon stopped): relative toggle starts guard.sh
        marker = os.path.join(self.tmpdir, "guard_started")
        with open(self.guard_script, "w", encoding="ascii") as fh:
            fh.write(f"#!/bin/sh\necho started > {marker}\nexit 0\n")
        os.chmod(self.guard_script, 0o755)

        res_on = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
        self.assertTrue(res_on["ok"], res_on)
        self.assertEqual(res_on["guard"], "on")
        self.assertEqual(res_on["msg"], "guard ON")
        self.assertTrue(os.path.isfile(marker))

    def test_guard_toggle_stale_pid_starts_daemon(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        with open(pidf, "w", encoding="ascii") as fh:
            fh.write("999999\n")

        with mock.patch("deck_server._pid_is_alive", return_value=None):
            with mock.patch("deck_server.subprocess.run", return_value=mock.Mock(returncode=0)) as mrun:
                res = deck_server.do_action({"action": "guard_toggle", "value": "toggle"}, auth_token=self.token)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["guard"], "on")
        mrun.assert_called_once_with(["sh", self.guard_script], start_new_session=True)

    def test_guard_toggle_explicit_values_and_errors(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")

        # Explicit "off" when not running is idempotent
        res_off = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertTrue(res_off["ok"], res_off)
        self.assertEqual(res_off["guard"], "off")
        self.assertEqual(self._read(statef), "off 0 now")

        # Explicit "on"
        res_on = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertTrue(res_on["ok"], res_on)
        self.assertEqual(res_on["guard"], "on")

        # Invalid value
        res_bad = deck_server.do_action({"action": "guard_toggle", "value": "maybe"}, auth_token=self.token)
        self.assertFalse(res_bad["ok"])
        self.assertTrue(res_bad.get("err"))

        # Subprocess OSError
        with mock.patch("deck_server.subprocess.run", side_effect=OSError("sh not found")):
            res_err = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertFalse(res_err["ok"])
        self.assertIn("sh not found", res_err["err"])
        self.assertTrue(res_err.get("msg"))

        # Non-zero return code from guard.sh
        with mock.patch("deck_server.subprocess.run", return_value=mock.Mock(returncode=127)):
            res_rc = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertFalse(res_rc["ok"])
        self.assertIn("127", res_rc["err"])
        self.assertFalse(os.path.exists(pidf) and self._read(pidf))

    # --- Selfpull tests ---

    def test_selfpull_unreachable_port_returns_ok_false(self):
        closed_port = _unused_local_port()
        deck_server.SELFPULL_BASE_URL = f"http://127.0.0.1:{closed_port}"
        res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertEqual(res["succeeded"], 0)
        self.assertEqual(res["failed"], len(deck_server.SELFPULL_FILES))
        self.assertTrue(res.get("err"))
        self.assertTrue(res.get("msg"))
        self.assertEqual(len(res["pulled"]), len(deck_server.SELFPULL_FILES))

    def test_selfpull_full_success_and_partial_failure(self):
        all_files = {name: f"# content of {name}\n".encode("utf-8") for name in deck_server.SELFPULL_FILES}

        class Handler(_FakeSelfpullHandler):
            files = dict(all_files)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            deck_server.SELFPULL_BASE_URL = f"http://127.0.0.1:{port}"

            # 1. Full success
            res_ok = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual(res_ok["succeeded"], len(deck_server.SELFPULL_FILES))
            self.assertEqual(res_ok["failed"], 0)
            self.assertIn(f"{len(deck_server.SELFPULL_FILES)}/{len(deck_server.SELFPULL_FILES)}", res_ok["msg"])
            for name, content in all_files.items():
                with open(os.path.join(self.pull_dest, name), "rb") as fh:
                    self.assertEqual(fh.read(), content)

            # 2. Partial failure (drop 2 files)
            Handler.files.pop("rf_watchdog.py")
            Handler.files.pop("index.html")
            res_part = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)
            self.assertFalse(res_part["ok"])
            self.assertEqual(res_part["succeeded"], len(deck_server.SELFPULL_FILES) - 2)
            self.assertEqual(res_part["failed"], 2)
            self.assertIn("rf_watchdog.py", res_part["err"])
            self.assertIn("index.html", res_part["err"])
            self.assertTrue(res_part.get("msg"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    # --- HTTP /api/action + Command Receipts integration test ---

    def test_http_api_action_records_command_receipts(self):
        closed_port = _unused_local_port()
        deck_server.SELFPULL_BASE_URL = f"http://127.0.0.1:{closed_port}"

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"

            def post_action(payload):
                req = urllib.request.Request(
                    base + "/api/action",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self.token}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            st1, d1 = post_action({"action": "governor"})
            self.assertEqual(st1, 200)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["gov"], "interactive")
            self.assertIn("interactive", d1["msg"])

            st2, d2 = post_action({"action": "brightness"})
            self.assertEqual(st2, 200)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["v"], 151)
            self.assertIn("151/255", d2["msg"])

            st3, d3 = post_action({"action": "selfpull"})
            self.assertEqual(st3, 200)
            self.assertFalse(d3["ok"])
            self.assertTrue(d3.get("err"))
            self.assertTrue(d3.get("msg"))

            # Verify ACTLOG_JSONL recorded all three outcomes honestly
            with open(self.actlog_path, "r", encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual([r["action"] for r in rows], ["governor", "brightness", "selfpull"])
            self.assertTrue(rows[0]["result"]["ok"])
            self.assertTrue(rows[1]["result"]["ok"])
            self.assertFalse(rows[2]["result"]["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
