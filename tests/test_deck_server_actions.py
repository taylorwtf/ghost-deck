#!/usr/bin/env python3
"""Unit tests for Ghost Deck ACT subprocess decoupling, decode locking, and atomic persist_decode."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestDeckServerActions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_actions_")
        self.token = "test-actions-token-0123456789abcdef"

        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_sent = deck_server.SENT
        self._orig_service_sh = deck_server.STAGE2_SERVICE_SH
        self._orig_events = list(deck_server.STATE["last_evt"])

        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = self.tmpdir
        deck_server.STAGE2_SERVICE_SH = os.path.join(self.tmpdir, "service.sh")
        with deck_server.LOCK:
            deck_server.STATE["last_evt"].clear()

    def tearDown(self):
        # Ensure decode lock is never left held across tests
        if deck_server._DECODE_LOCK.locked():
            try:
                deck_server._DECODE_LOCK.release()
            except RuntimeError:
                pass
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.SENT = self._orig_sent
        deck_server.STAGE2_SERVICE_SH = self._orig_service_sh
        with deck_server.LOCK:
            deck_server.STATE["last_evt"].clear()
            deck_server.STATE["last_evt"].extend(self._orig_events)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Detached subprocess launches
    # ------------------------------------------------------------------

    def test_guard_toggle_start_launches_detached_popen(self):
        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)

        self.assertEqual(res, {"ok": True})
        mock_run.assert_not_called()
        mock_popen.assert_called_once_with(
            ["sh", "/data/adb/modules/tb-x704v-edge/guard.sh"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def test_guard_toggle_off_kills_running_pid(self):
        pidf = os.path.join(self.tmpdir, "guard-daemon.pid")
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("4242")

        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"},
                auth_token=self.token,
            )

        self.assertEqual(res, {"ok": True})
        mock_popen.assert_not_called()
        mock_run.assert_called_once_with(["kill", "4242"])
        with open(pidf, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")
        with open(os.path.join(self.tmpdir, "guard.state"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "off 0 now")

    def test_restart_chroot_launches_detached_popen(self):
        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action({"action": "restart_chroot"}, auth_token=self.token)

        self.assertEqual(res, {"ok": True})
        mock_run.assert_not_called()
        mock_popen.assert_called_once_with(
            ["sh", "-c", "sleep 1; pkill -f deck_server; sh /data/adb/modules/tb-x704v-edge/chroot-up.sh"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def test_reload_kiosk_launches_single_detached_shell_command(self):
        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
             mock.patch.object(deck_server.subprocess, "run") as mock_run:
            res = deck_server.do_action({"action": "reload_kiosk"}, auth_token=self.token)

        self.assertEqual(res, {"ok": True})
        mock_run.assert_not_called()
        mock_popen.assert_called_once()
        args, kwargs = mock_popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[:2], ["sh", "-c"])
        self.assertIn("/system/bin/am force-stop com.local.deckkiosk", cmd[2])
        self.assertIn("sleep", cmd[2])
        self.assertIn("/system/bin/am start -n com.local.deckkiosk/.MainActivity", cmd[2])
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
        self.assertTrue(kwargs.get("start_new_session"))

    # ------------------------------------------------------------------
    # Decode background execution & concurrency lock
    # ------------------------------------------------------------------

    def test_decode_rejects_overlapping_call_and_releases_lock(self):
        started = threading.Event()
        release = threading.Event()
        done = threading.Event()

        def fake_run(cmd, **kwargs):
            started.set()
            release.wait(timeout=5)
            return subprocess.CompletedProcess(cmd, 0, stdout="decoded 3 cells\n", stderr="")

        orig_evt = deck_server.evt

        def spy_evt(src, msg):
            orig_evt(src, msg)
            if src == "LTE":
                done.set()

        with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run) as mock_run, \
             mock.patch.object(deck_server, "evt", side_effect=spy_evt):
            first = deck_server.do_action({"action": "decode"}, auth_token=self.token)
            self.assertTrue(first.get("ok"))
            self.assertTrue(first.get("started"))
            self.assertTrue(started.wait(timeout=2), "decode background thread did not start")

            # Overlapping call while first decode is still running must fail fast as busy
            second = deck_server.do_action({"action": "decode"}, auth_token=self.token)
            self.assertEqual(
                second,
                {"ok": False, "busy": True, "err": "decode already running"},
            )
            self.assertEqual(mock_run.call_count, 1)

            # Allow first decode to complete and verify lock release + event logging
            release.set()
            self.assertTrue(done.wait(timeout=2), "decode background thread did not log completion")

            # Wait briefly for finally block to release the lock
            self.assertTrue(deck_server._DECODE_LOCK.acquire(timeout=2))
            deck_server._DECODE_LOCK.release()

            with deck_server.LOCK:
                lte_events = [e for e in deck_server.STATE["last_evt"] if e["src"] == "LTE"]
            self.assertTrue(lte_events)
            self.assertIn("decoded 3 cells", lte_events[-1]["msg"])

    def test_decode_releases_lock_on_timeout_or_exception(self):
        for exc in (
            subprocess.TimeoutExpired(cmd=["lte_decode.py"], timeout=300),
            RuntimeError("boom"),
        ):
            done = threading.Event()
            orig_evt = deck_server.evt

            def spy_evt(src, msg, _done=done):
                orig_evt(src, msg)
                if src == "LTE":
                    _done.set()

            with mock.patch.object(deck_server.subprocess, "run", side_effect=exc), \
                 mock.patch.object(deck_server, "evt", side_effect=spy_evt):
                res = deck_server.do_action({"action": "decode"}, auth_token=self.token)
                self.assertTrue(res.get("ok"))
                self.assertTrue(done.wait(timeout=2), f"background thread did not log error for {exc!r}")

            # Lock must be released in finally
            self.assertTrue(
                deck_server._DECODE_LOCK.acquire(timeout=2),
                f"_DECODE_LOCK remained held after {exc!r}",
            )
            deck_server._DECODE_LOCK.release()

    # ------------------------------------------------------------------
    # Atomic persist_decode writes
    # ------------------------------------------------------------------

    def test_persist_decode_writes_atomically_preserves_mode_and_is_idempotent(self):
        sp = deck_server.STAGE2_SERVICE_SH
        original = "#!/system/bin/sh\necho boot\n"
        with open(sp, "w", encoding="utf-8") as fh:
            fh.write(original)
        os.chmod(sp, 0o755)

        fsync_calls = []
        replace_calls = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)

        def spy_replace(src, dst):
            replace_calls.append((src, dst))
            return real_replace(src, dst)

        with mock.patch.object(deck_server.os, "fsync", side_effect=spy_fsync), \
             mock.patch.object(deck_server.os, "replace", side_effect=spy_replace):
            res = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)

        self.assertEqual(res, {"ok": True, "updated": True})
        self.assertEqual(len(fsync_calls), 1)
        self.assertEqual(len(replace_calls), 1)
        tmp_src, dst = replace_calls[0]
        self.assertEqual(dst, sp)
        self.assertEqual(os.path.dirname(tmp_src), os.path.dirname(sp))

        # Mode bits preserved and no leftover temp files
        self.assertEqual(stat.S_IMODE(os.stat(sp).st_mode), 0o755)
        self.assertEqual(os.listdir(self.tmpdir), ["service.sh"])

        with open(sp, "r", encoding="utf-8") as fh:
            updated = fh.read()
        self.assertTrue(updated.startswith(original))
        self.assertIn("lte_decode", updated)

        # Second call is idempotent
        with mock.patch.object(deck_server.os, "replace") as mock_replace:
            res2 = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)
        self.assertEqual(res2, {"ok": True, "updated": False})
        mock_replace.assert_not_called()

    def test_persist_decode_failure_before_replace_leaves_original_and_cleans_tmp(self):
        sp = deck_server.STAGE2_SERVICE_SH
        original = "#!/system/bin/sh\necho keep-me\n"
        with open(sp, "w", encoding="utf-8") as fh:
            fh.write(original)
        os.chmod(sp, 0o750)

        # Fail during fsync (before os.replace)
        with mock.patch.object(deck_server.os, "fsync", side_effect=OSError("disk full")), \
             mock.patch.object(deck_server.os, "replace") as mock_replace:
            res = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)

        self.assertFalse(res.get("ok"))
        self.assertIn("disk full", res.get("err", ""))
        mock_replace.assert_not_called()

        # Original file untouched and temp file deleted
        with open(sp, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original)
        self.assertEqual(stat.S_IMODE(os.stat(sp).st_mode), 0o750)
        self.assertEqual(os.listdir(self.tmpdir), ["service.sh"])

        # Also test failure during os.replace itself
        with mock.patch.object(deck_server.os, "replace", side_effect=OSError("replace failed")):
            res2 = deck_server.do_action({"action": "persist_decode"}, auth_token=self.token)

        self.assertFalse(res2.get("ok"))
        self.assertIn("replace failed", res2.get("err", ""))
        with open(sp, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original)
        self.assertEqual(os.listdir(self.tmpdir), ["service.sh"])


if __name__ == "__main__":
    unittest.main()
