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
        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = self.tmpdir
        deck_server.WEBHOOK_URL = ""

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.SENT = self._orig_sent
        deck_server.WEBHOOK_URL = self._orig_webhook
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_restart_chroot_writes_atomic_request_file(self):
        with mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run, \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "queued": True, "scope": "chroot+sshd"})
        mock_run.assert_not_called()
        mock_popen.assert_not_called()
        mock_evt.assert_called_once_with("CTRL", "chroot+sshd restart queued")
        req_path = os.path.join(self.tmpdir, "restart_chroot.req")
        self.assertTrue(os.path.isfile(req_path))
        self.assertFalse(os.path.islink(req_path))
        st = os.lstat(req_path)
        self.assertEqual(st.st_mode & 0o777, 0o600)
        with open(req_path, "r", encoding="utf-8") as f:
            self.assertTrue(f.read().strip())
        leftover_tmp = [fn for fn in os.listdir(self.tmpdir) if fn.endswith(".tmp")]
        self.assertEqual(leftover_tmp, [])

    def test_restart_chroot_write_error_returns_err_dict(self):
        with mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
             mock.patch.object(deck_server, "_write_op_file_atomic", side_effect=OSError("disk full")), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("disk full", res["err"])
        mock_evt.assert_not_called()

    def test_restart_chroot_requires_auth_and_omits_legacy_pkill_or_chroot_up(self):
        with mock.patch.object(deck_server, "DECK_DIR", self.tmpdir):
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token="wrong-token")
        self.assertEqual(res, {"ok": False, "err": "unauthorized"})
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "restart_chroot.req")))
        with open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("chroot-up.sh", src)
        self.assertNotIn("pkill -f deck_server", src)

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
        self.assertIn("/system/bin", run_kwargs.get("env", {}).get("PATH", "").split(os.pathsep))
        mock_popen.assert_called_once()
        _, popen_kwargs = mock_popen.call_args
        self.assertIn("/system/bin", popen_kwargs.get("env", {}).get("PATH", "").split(os.pathsep))
        self.assertTrue(popen_kwargs.get("start_new_session"))
        self.assertEqual(popen_kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(popen_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(popen_kwargs.get("stderr"), subprocess.DEVNULL)

    def test_reload_kiosk_injects_system_bin_on_path_without_duplication(self):
        chroot_path = "/usr/bin:/bin:/usr/sbin:/sbin"
        with mock.patch.dict(os.environ, {"PATH": chroot_path}, clear=False), \
             mock.patch.object(deck_server.subprocess, "run") as mock_run, \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "reload_kiosk"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_run.assert_called_once()
        mock_popen.assert_called_once()
        run_path = mock_run.call_args.kwargs.get("env", {}).get("PATH", "")
        popen_path = mock_popen.call_args.kwargs.get("env", {}).get("PATH", "")
        self.assertEqual(run_path, "/system/bin:" + chroot_path)
        self.assertEqual(popen_path, "/system/bin:" + chroot_path)

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/system/bin:/bin"}, clear=False), \
             mock.patch.object(deck_server.subprocess, "run") as mock_run, \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "reload_kiosk"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            mock_run.call_args.kwargs["env"]["PATH"].split(os.pathsep).count("/system/bin"),
            1,
        )
        self.assertEqual(
            mock_popen.call_args.kwargs["env"]["PATH"].split(os.pathsep).count("/system/bin"),
            1,
        )

    def test_guard_toggle_on_uses_detached_popen(self):
        fake_proc = mock.Mock(pid=5432)
        fake_proc.poll.return_value = None

        def _fake_popen(cmd, **kwargs):
            if "--ready-file" in cmd:
                ready_path = cmd[cmd.index("--ready-file") + 1]
                with open(ready_path, "w", encoding="utf-8") as fh:
                    json.dump({"status": "ok", "reason": None, "mode": "charging", "pid": 5432}, fh)
            return fake_proc

        with mock.patch.object(deck_server.subprocess, "Popen", side_effect=_fake_popen) as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run, \
             mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True):
            res = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "pid": 5432})
        mock_run.assert_not_called()
        mock_popen.assert_called_once()
        args, kwargs = mock_popen.call_args
        self.assertEqual(args[0][1], deck_server.GUARD_SCRIPT)
        self.assertIn("--guard-state-path", args[0])
        self.assertIn(os.path.join(self.tmpdir, "guard.state"), args[0])
        self.assertIn("--ready-file", args[0])
        self.assertFalse(os.path.exists(args[0][args[0].index("--ready-file") + 1]))
        self.assertEqual(kwargs.get("env", {}).get("DECK_LAB_POWER_PROFILE"), "1")
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)

    def test_guard_toggle_off_kills_and_clears_pid_file(self):
        pidf = os.path.join(self.tmpdir, "guard-daemon.pid")
        with open(pidf, "w", encoding="utf-8") as f:
            f.write("4321")
        with mock.patch.object(deck_server, "_is_guard_pid_alive", side_effect=[True, False]), \
             mock.patch.object(deck_server.os, "kill") as mock_kill, \
             mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            res = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        mock_kill.assert_called_once_with(4321, signal.SIGTERM)
        mock_popen.assert_not_called()
        with open(pidf, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

    def test_guard_toggle_off_dead_pid_restores_pmic_and_reports_standby_on_failure(self):
        pidf = os.path.join(self.tmpdir, "guard-daemon.pid")
        statef = os.path.join(self.tmpdir, "guard.state")
        with open(pidf, "w", encoding="utf-8") as f:
            f.write("4321")

        mock_restore_fail = mock.Mock(
            return_value={"ok": False, "error": "PMIC control battery/charging_enabled is not writable"}
        )
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=False), \
             mock.patch.object(deck_server, "_import_restore_paused_pmic_charging", return_value=mock_restore_fail), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res_fail = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)

        self.assertFalse(res_fail["ok"])
        self.assertIn("not writable", res_fail["err"])
        mock_restore_fail.assert_called_once()
        mock_evt.assert_not_called()
        with open(statef, "r", encoding="utf-8") as f:
            self.assertEqual(f.read().split()[0], "standby")

        with open(pidf, "w", encoding="utf-8") as f:
            f.write("4321")
        mock_restore_ok = mock.Mock(return_value={"ok": True, "reason": "restored", "restored": [], "skipped": [], "failed": []})
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=False), \
             mock.patch.object(deck_server, "_import_restore_paused_pmic_charging", return_value=mock_restore_ok), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res_ok = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=self.token)

        self.assertEqual(res_ok, {"ok": True})
        mock_restore_ok.assert_called_once()
        mock_evt.assert_called_once_with("CTRL", "guard OFF")
        with open(statef, "r", encoding="utf-8") as f:
            self.assertEqual(f.read().split()[0], "off")

    def test_governor_writes_with_context_manager_and_handles_os_error(self):
        gov_file = os.path.join(self.tmpdir, "scaling_governor")
        with open(gov_file, "w", encoding="utf-8") as f:
            f.write("interactive")
        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_file]), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "powersave"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "gov": "powersave", "updated": 1})
        mock_evt.assert_called_once_with("CTRL", "governor -> powersave")
        with open(gov_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "powersave")

        missing_file = os.path.join(self.tmpdir, "no_such_dir", "scaling_governor")
        with mock.patch.object(deck_server.glob, "glob", return_value=[missing_file]), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertIn("err", res)
        self.assertEqual(res["rolled_back"], 0)
        mock_evt.assert_not_called()

    def test_governor_empty_glob_fails_closed_without_evt(self):
        with mock.patch.object(deck_server.glob, "glob", return_value=[]), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "powersave"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False, "err": "no cpufreq scaling_governor nodes found"})
        mock_evt.assert_not_called()

    def test_governor_invalid_value_rejects_before_touching_sysfs(self):
        with mock.patch.object(deck_server.glob, "glob") as mock_glob, \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "invalid"}, auth_token=self.token)
        self.assertEqual(res, {"ok": False})
        mock_glob.assert_not_called()
        mock_evt.assert_not_called()

    def test_governor_multi_node_success_reports_updated_count(self):
        cpu0 = os.path.join(self.tmpdir, "cpu0_scaling_governor")
        cpu1 = os.path.join(self.tmpdir, "cpu1_scaling_governor")
        cpu2 = os.path.join(self.tmpdir, "cpu2_scaling_governor")
        for path, val in ((cpu0, "interactive\n"), (cpu1, "interactive\n"), (cpu2, "powersave\n")):
            with open(path, "w", encoding="utf-8") as f:
                f.write(val)
        with mock.patch.object(deck_server.glob, "glob", return_value=[cpu2, cpu0, cpu1]), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "gov": "performance", "updated": 3})
        mock_evt.assert_called_once_with("CTRL", "governor -> performance")
        for path in (cpu0, cpu1, cpu2):
            with open(path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "performance")

    def test_governor_mid_loop_os_error_rolls_back_in_reverse_order(self):
        cpu0 = os.path.join(self.tmpdir, "cpu0_scaling_governor")
        cpu1 = os.path.join(self.tmpdir, "cpu1_scaling_governor")
        cpu2 = os.path.join(self.tmpdir, "cpu2_scaling_governor")
        with open(cpu0, "w", encoding="utf-8") as f:
            f.write("interactive\n")
        with open(cpu1, "w", encoding="utf-8") as f:
            f.write("ondemand\n")
        with open(cpu2, "w", encoding="utf-8") as f:
            f.write("schedutil\n")

        real_open = open
        write_order = []

        def _fake_open(path, mode="r", *args, **kwargs):
            if mode == "w":
                write_order.append(path)
                if path == cpu2:
                    raise PermissionError("cpu2 read-only")
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(deck_server.glob, "glob", return_value=[cpu2, cpu0, cpu1]), \
             mock.patch("builtins.open", side_effect=_fake_open), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "powersave"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertIn("cpu2 read-only", res["err"])
        self.assertEqual(res["rolled_back"], 2)
        mock_evt.assert_not_called()
        # Sorted forward writes: cpu0, cpu1, cpu2 (fails); reverse rollback: cpu1, cpu0
        self.assertEqual(write_order, [cpu0, cpu1, cpu2, cpu1, cpu0])
        with open(cpu0, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "interactive")
        with open(cpu1, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "ondemand")
        with open(cpu2, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "schedutil\n")

    def test_governor_rollback_ignores_secondary_os_error_and_unreadable_prior(self):
        cpu0 = os.path.join(self.tmpdir, "cpu0_scaling_governor")
        cpu1 = os.path.join(self.tmpdir, "cpu1_scaling_governor")
        cpu2 = os.path.join(self.tmpdir, "cpu2_scaling_governor")
        cpu3 = os.path.join(self.tmpdir, "cpu3_scaling_governor")
        for path, val in ((cpu0, "interactive"), (cpu1, "ondemand"), (cpu2, "powersave"), (cpu3, "interactive")):
            with open(path, "w", encoding="utf-8") as f:
                f.write(val)

        real_open = open
        cpu1_writes = 0

        def _fake_open(path, mode="r", *args, **kwargs):
            nonlocal cpu1_writes
            if path == cpu2 and mode == "r":
                raise PermissionError("cpu2 unreadable")
            if path == cpu3 and mode == "w":
                raise OSError("cpu3 write failed")
            if path == cpu1 and mode == "w":
                cpu1_writes += 1
                if cpu1_writes == 2:
                    raise OSError("cpu1 rollback write failed")
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(deck_server.glob, "glob", return_value=[cpu0, cpu1, cpu2, cpu3]), \
             mock.patch("builtins.open", side_effect=_fake_open), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertIn("cpu3 write failed", res["err"])
        # cpu2 had no prior snapshot, cpu1 rollback failed, cpu0 rolled back -> 1
        self.assertEqual(res["rolled_back"], 1)
        mock_evt.assert_not_called()
        with open(cpu0, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "interactive")
        with open(cpu1, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "performance")
        with open(cpu2, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "performance")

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

    def test_decode_action_success_busy_and_error_exit_codes(self):
        ok_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=0,
            stdout='{"rrc_parsed": 3, "cells": 1, "mibs": 1, "pages": 0}\n',
            stderr="",
        )
        with mock.patch.object(deck_server.subprocess, "run", return_value=ok_proc) as mock_run:
            res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertIn('"rrc_parsed": 3', res["out"])
        mock_run.assert_called_once()

        busy_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=2,
            stdout="",
            stderr="decode_busy\n",
        )
        with mock.patch.object(deck_server.subprocess, "run", return_value=busy_proc):
            res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertEqual(
            res,
            {"ok": False, "busy": True, "err": "decode already in progress"},
        )

        err_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=1,
            stdout="",
            stderr="db_err database is locked\n",
        )
        with mock.patch.object(deck_server.subprocess, "run", return_value=err_proc):
            res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertEqual(res["returncode"], 1)
        self.assertIn("db_err database is locked", res["err"])

        silent_err_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=1,
            stdout="",
            stderr="",
        )
        with mock.patch.object(deck_server.subprocess, "run", return_value=silent_err_proc):
            res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
        self.assertFalse(res["ok"])
        self.assertEqual(res["err"], "decode failed (exit 1)")

    def test_decode_action_in_process_lock_rejects_overlapping_request(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_run(*args, **kwargs):
            calls.append(args)
            entered.set()
            release.wait(timeout=5)
            return subprocess.CompletedProcess(
                args=args[0], returncode=0, stdout='{"rrc_parsed": 0}\n', stderr=""
            )

        with mock.patch.object(deck_server.subprocess, "run", side_effect=slow_run):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fut1 = pool.submit(deck_server.do_action, {"action": "decode"}, self.token)
                self.assertTrue(entered.wait(timeout=5), "first decode did not enter subprocess.run")
                res2 = deck_server.do_action({"action": "decode"}, auth_token=self.token)
                self.assertEqual(
                    res2,
                    {"ok": False, "busy": True, "err": "decode already in progress"},
                )
                release.set()
                res1 = fut1.result(timeout=5)
                self.assertTrue(res1["ok"])

            # Lock must be released after first call finishes
            release.set()
            res3 = deck_server.do_action({"action": "decode"}, auth_token=self.token)
            self.assertTrue(res3["ok"])

        self.assertEqual(len(calls), 2)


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

    def test_api_action_decode_error_and_busy_logged_in_actlog(self):
        err_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=1,
            stdout="",
            stderr="db_err commit failed\n",
        )
        busy_proc = subprocess.CompletedProcess(
            args=["lte_decode.py", "--once"],
            returncode=2,
            stdout="",
            stderr="decode_busy\n",
        )
        with mock.patch.object(deck_server.subprocess, "run", side_effect=[err_proc, busy_proc]):
            code1, body1 = self._post_json("/api/action", {"action": "decode"})
            code2, body2 = self._post_json("/api/action", {"action": "decode"})

        self.assertEqual(code1, 200)
        self.assertFalse(body1["ok"])
        self.assertIn("db_err commit failed", body1["err"])

        self.assertEqual(code2, 200)
        self.assertEqual(
            body2,
            {"ok": False, "busy": True, "err": "decode already in progress"},
        )

        with open(self.actlog_file, "r", encoding="utf-8") as f:
            recs = [json.loads(ln) for ln in f.read().splitlines() if ln.strip()]
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["action"], "decode")
        self.assertFalse(recs[0]["result"]["ok"])
        self.assertIn("db_err commit failed", recs[0]["result"]["err"])
        self.assertEqual(recs[1]["action"], "decode")
        self.assertFalse(recs[1]["result"]["ok"])
        self.assertTrue(recs[1]["result"]["busy"])


if __name__ == "__main__":
    unittest.main()
