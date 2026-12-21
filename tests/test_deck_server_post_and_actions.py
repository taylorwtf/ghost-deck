#!/usr/bin/env python3
"""Regression tests for hardened do_action controls and do_POST safety in deck_server.py."""

import concurrent.futures
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestDoActionHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_action_test_")
        self.token = "action-test-token-0123456789abcdef"
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_sent = deck_server.SENT
        self._orig_webhook = deck_server.WEBHOOK_URL
        self._orig_gov = deck_server.STATE.get("gov")
        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = self.tmpdir
        deck_server.WEBHOOK_URL = ""

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.SENT = self._orig_sent
        deck_server.WEBHOOK_URL = self._orig_webhook
        deck_server.STATE["gov"] = self._orig_gov
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_restart_chroot_uses_detached_popen(self):
        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_run.assert_not_called()
        mock_popen.assert_called_once()
        args, kwargs = mock_popen.call_args
        self.assertIn("chroot-up.sh", args[0][-1])
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)

    def test_restart_chroot_popen_error_returns_err_dict(self):
        with mock.patch.object(deck_server.subprocess, "Popen", side_effect=OSError("spawn failed")):
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("spawn failed", res["err"])

    def test_reload_kiosk_force_stop_timeout_tolerated_and_start_detached(self):
        with mock.patch.object(
            deck_server.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["am"], timeout=5),
        ) as mock_run, mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "reload_kiosk"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_run.assert_called_once()
        _, run_kwargs = mock_run.call_args
        self.assertIsNotNone(run_kwargs.get("timeout"))
        mock_popen.assert_called_once()
        _, popen_kwargs = mock_popen.call_args
        self.assertTrue(popen_kwargs.get("start_new_session"))
        self.assertEqual(popen_kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(popen_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(popen_kwargs.get("stderr"), subprocess.DEVNULL)

    def test_guard_toggle_on_uses_detached_popen(self):
        fake_proc = mock.Mock(pid=5432)
        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "pid": 5432})
        mock_run.assert_not_called()
        mock_popen.assert_called_once()
        args, kwargs = mock_popen.call_args
        self.assertEqual(args[0][1], deck_server.GUARD_SCRIPT)
        self.assertIn("--guard-state-path", args[0])
        self.assertIn(os.path.join(self.tmpdir, "guard.state"), args[0])
        self.assertEqual(kwargs.get("env", {}).get("DECK_LAB_POWER_PROFILE"), "1")
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)

    def test_guard_toggle_off_kills_and_clears_pid_file(self):
        pidf = os.path.join(self.tmpdir, "guard-daemon.pid")
        with open(pidf, "w", encoding="utf-8") as f:
            f.write("4321")
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill") as mock_kill, \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_kill.assert_called_once_with(4321, signal.SIGTERM)
        mock_popen.assert_not_called()
        with open(pidf, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

    def test_governor_writes_with_context_manager_and_handles_os_error(self):
        gov_file = os.path.join(self.tmpdir, "scaling_governor")
        with open(gov_file, "w", encoding="utf-8") as f:
            f.write("interactive")
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]):
            res = deck_server.do_action({"action": "governor", "value": "powersave"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "gov": "powersave"})
        with open(gov_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "powersave")

        missing_file = os.path.join(self.tmpdir, "no_such_dir", "scaling_governor")
        with mock.patch.object(deck_server.glob, "glob", return_value=[missing_file]):
            res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("err", res)

    def test_brightness_invalid_values_and_os_error_return_err_dict(self):
        for bad_val in ("notanint", None, True, False, [], {}):
            res = deck_server.do_action({"action": "brightness", "value": bad_val}, auth_token=self.token)
            self.assertFalse(res["ok"], f"Expected failure for brightness={bad_val!r}")
            self.assertIn("err", res)

        with mock.patch("builtins.open", side_effect=PermissionError("sysfs read-only")):
            res = deck_server.do_action({"action": "brightness", "value": 150}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("sysfs read-only", res["err"])

    def test_brightness_clamps_and_writes_cleanly(self):
        bright_file = os.path.join(self.tmpdir, "brightness")
        real_open = open

        def _fake_open(path, *args, **kwargs):
            if path == "/sys/class/leds/lcd-backlight/brightness":
                return real_open(bright_file, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(deck_server, "rd", return_value="200"), \
             mock.patch("builtins.open", side_effect=_fake_open):
            res = deck_server.do_action({"action": "brightness", "value": 999}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "v": 200})
        with open(bright_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "200")

    def test_guard_toggle_omitted_and_toggle_modes_and_invalid_value(self):
        pidf = os.path.join(self.tmpdir, "guard-daemon.pid")
        fake_proc = mock.Mock(pid=6543)

        # Stopped -> omitted value starts guard
        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as mock_popen:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "pid": 6543})
        mock_popen.assert_called_once()

        # Live -> "toggle" stops guard
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill") as mock_kill, \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "guard_toggle", "value": "toggle"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_kill.assert_called_once_with(6543, signal.SIGTERM)
        mock_popen.assert_not_called()
        with open(pidf, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

        # Live -> omitted value also stops guard
        with open(pidf, "w", encoding="utf-8") as f:
            f.write("7777\n")
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill") as mock_kill:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_kill.assert_called_once_with(7777, signal.SIGTERM)

        # Unknown values are rejected with error dict
        for bad_val in ("invalid", "", 123, True):
            res = deck_server.do_action({"action": "guard_toggle", "value": bad_val}, auth_token=self.token)
            self.assertFalse(res["ok"], f"Expected failure for guard_toggle={bad_val!r}")
            self.assertIn("err", res)

    def test_governor_cycle_and_omitted_modes_and_fallbacks(self):
        gov_file = os.path.join(self.tmpdir, "scaling_governor")
        with open(gov_file, "w", encoding="utf-8") as f:
            f.write("powersave")

        # Omitted value -> interactive
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]):
            res1 = deck_server.do_action({"action": "governor"}, auth_token=self.token)
        self.assertEqual(res1, {"ok": True, "gov": "interactive"})
        self.assertEqual(deck_server.STATE["gov"], "interactive")

        # Explicit "cycle" -> performance
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]):
            res2 = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertEqual(res2, {"ok": True, "gov": "performance"})
        self.assertEqual(deck_server.STATE["gov"], "performance")

        # Explicit None -> wraps to powersave
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]):
            res3 = deck_server.do_action({"action": "governor", "value": None}, auth_token=self.token)
        self.assertEqual(res3, {"ok": True, "gov": "powersave"})
        self.assertEqual(deck_server.STATE["gov"], "powersave")

        # Unreadable sysfs falls back to STATE["gov"]
        deck_server.STATE["gov"] = "interactive"
        with mock.patch.object(deck_server.glob, "glob", return_value=[]), \
             mock.patch.object(deck_server, "rd", return_value=None):
            res_fb = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertEqual(res_fb, {"ok": True, "gov": "performance"})
        self.assertEqual(deck_server.STATE["gov"], "performance")

        # Unknown sysfs governor falls back to powersave
        with open(gov_file, "w", encoding="utf-8") as f:
            f.write("schedutil")
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]):
            res_unk = deck_server.do_action({"action": "governor", "value": "cycle"}, auth_token=self.token)
        self.assertEqual(res_unk, {"ok": True, "gov": "powersave"})
        self.assertEqual(deck_server.STATE["gov"], "powersave")

        # Invalid explicit governor still returns {"ok": False}
        res_bad = deck_server.do_action({"action": "governor", "value": "ondemand"}, auth_token=self.token)
        self.assertEqual(res_bad, {"ok": False})

    def test_brightness_step_omitted_wrap_fallback_and_low_max(self):
        bright_file = os.path.join(self.tmpdir, "brightness")
        max_file = os.path.join(self.tmpdir, "max_brightness")
        real_open = open

        def _fake_open(path, *args, **kwargs):
            if path == "/sys/class/leds/lcd-backlight/brightness":
                return real_open(bright_file, *args, **kwargs)
            if path == "/sys/class/leds/lcd-backlight/max_brightness":
                return real_open(max_file, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        with open(max_file, "w", encoding="utf-8") as f:
            f.write("255")
        with open(bright_file, "w", encoding="utf-8") as f:
            f.write("200")

        with mock.patch("builtins.open", side_effect=_fake_open):
            # Omitted value steps from 200 -> 251 (step = round(255/5) = 51)
            res1 = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
            self.assertEqual(res1, {"ok": True, "v": 251})
            # Explicit "step" clamps at max_brightness (255)
            res2 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
            self.assertEqual(res2, {"ok": True, "v": 255})
            # At max_brightness wraps back to 10
            res3 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
            self.assertEqual(res3, {"ok": True, "v": 10})
            # Steps up cleanly from 10 -> 61
            res4 = deck_server.do_action({"action": "brightness"}, auth_token=self.token)
            self.assertEqual(res4, {"ok": True, "v": 61})

        # Unreadable current brightness falls back to 128
        os.unlink(bright_file)
        with mock.patch("builtins.open", side_effect=_fake_open):
            res_fb = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
        self.assertEqual(res_fb, {"ok": True, "v": 128})

        # Panel with max_brightness < 10 never exceeds mx
        with open(max_file, "w", encoding="utf-8") as f:
            f.write("5")
        with open(bright_file, "w", encoding="utf-8") as f:
            f.write("4")
        with mock.patch("builtins.open", side_effect=_fake_open):
            res_low1 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
            self.assertEqual(res_low1, {"ok": True, "v": 5})
            res_low2 = deck_server.do_action({"action": "brightness", "value": "step"}, auth_token=self.token)
            self.assertEqual(res_low2, {"ok": True, "v": 1})
            res_low_exp = deck_server.do_action({"action": "brightness", "value": 99}, auth_token=self.token)
            self.assertEqual(res_low_exp, {"ok": True, "v": 5})

    def test_webhook_closes_response_and_handles_url_error(self):
        deck_server.WEBHOOK_URL = "http://127.0.0.1:1/hook"

        class _FakeResp:
            def __init__(self):
                self.entered = False
                self.exited = False
                self.read_called = False

            def __enter__(self):
                self.entered = True
                return self

            def __exit__(self, exc_type, exc, tb):
                self.exited = True
                return False

            def read(self):
                self.read_called = True
                return b"ok"

        fake_resp = _FakeResp()
        with mock.patch.object(urllib.request, "urlopen", return_value=fake_resp):
            res = deck_server.do_action({"action": "webhook"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        self.assertTrue(fake_resp.entered)
        self.assertTrue(fake_resp.exited)
        self.assertTrue(fake_resp.read_called)

        with mock.patch.object(
            urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            res = deck_server.do_action({"action": "webhook"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("connection refused", res["err"])


class TestDoPostSafety(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_post_test_")
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.actlog_file = os.path.join(self.tmpdir, "actlog.jsonl")
        self.token = "post-safety-test-token-0123456789abcdef"

        self._orig_acks_file = deck_server.ACKS_FILE
        self._orig_actlog_file = deck_server.ACTLOG_JSONL
        self._orig_auth_token = deck_server.AUTH_TOKEN
        self._orig_max_post = deck_server.MAX_POST_BYTES

        deck_server.ACKS_FILE = self.acks_file
        deck_server.ACTLOG_JSONL = self.actlog_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.ACKS_FILE = self._orig_acks_file
        deck_server.ACTLOG_JSONL = self._orig_actlog_file
        deck_server.AUTH_TOKEN = self._orig_auth_token
        deck_server.MAX_POST_BYTES = self._orig_max_post
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _raw_http(self, raw_request):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_request.encode("utf-8"))
            sock.settimeout(3)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        head, _, body = raw.partition("\r\n\r\n")
        status_line = head.splitlines()[0] if head else ""
        code = int(status_line.split()[1]) if len(status_line.split()) >= 2 else 0
        return code, json.loads(body) if body else {}

    def _post_json(self, path, payload):
        raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, (bytes, bytearray)) else payload
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_invalid_content_length_returns_400_without_connection_drop(self):
        for bad_cl in ("notanint", "-5", "12.34", ""):
            req = (
                f"POST /api/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Length: {bad_cl}\r\n"
                f"\r\n"
            )
            code, body = self._raw_http(req)
            self.assertEqual(code, 400, f"Expected 400 for Content-Length={bad_cl!r}")
            self.assertFalse(body.get("ok"))

    def test_oversized_content_length_returns_413(self):
        oversized = deck_server.MAX_POST_BYTES + 1
        req = (
            f"POST /api/action HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Length: {oversized}\r\n"
            f"\r\n"
        )
        code, body = self._raw_http(req)
        self.assertEqual(code, 413)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("err"), "payload_too_large")

    def test_unknown_post_route_returns_404_and_does_not_call_do_action(self):
        with mock.patch.object(deck_server, "do_action") as mock_action:
            code, body = self._post_json("/api/completely-unknown-path", {"action": "webhook"})
        self.assertEqual(code, 404)
        self.assertFalse(body.get("ok"))
        mock_action.assert_not_called()

    def test_api_action_route_dispatches_and_rejects_non_dict(self):
        code, body = self._post_json("/api/action", b"[]")
        self.assertEqual(code, 400)
        self.assertFalse(body.get("ok"))

        with mock.patch.object(deck_server, "do_action", return_value={"ok": True, "echo": 1}) as mock_action:
            code, body = self._post_json("/api/action", {"action": "ping", "k": "v"})
        self.assertEqual(code, 200)
        self.assertEqual(body, {"ok": True, "echo": 1})
        mock_action.assert_called_once()

    def test_concurrent_ack_writes_lose_no_keys(self):
        keys = [f"k-{i}" for i in range(30)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(self._post_json, "/api/ack", {"id": k, "state": "ACK"}) for k in keys]
            results = [f.result() for f in futs]
        for code, body in results:
            self.assertEqual(code, 200)
            self.assertTrue(body.get("ok"))

        with open(self.acks_file, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(len(persisted), 30)
        for k in keys:
            self.assertEqual(persisted.get(k), "ACK")
        leftovers = [fn for fn in os.listdir(self.tmpdir) if fn.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_concurrent_action_calls_serialize_actlog_jsonl(self):
        count = 20
        with mock.patch.object(deck_server, "do_action", return_value={"ok": True}):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futs = [
                    pool.submit(self._post_json, "/api/action", {"action": "noop", "idx": i})
                    for i in range(count)
                ]
                results = [f.result() for f in futs]
        for code, body in results:
            self.assertEqual(code, 200)
            self.assertTrue(body.get("ok"))

        with open(self.actlog_file, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        self.assertEqual(len(lines), count)
        parsed = [json.loads(ln) for ln in lines]
        indices = sorted(int(rec["params"]["idx"]) for rec in parsed)
        self.assertEqual(indices, list(range(count)))


if __name__ == "__main__":
    unittest.main()
