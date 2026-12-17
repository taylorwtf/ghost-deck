#!/usr/bin/env python3
"""Unit tests for hardened /root/deck/logs/deck.log handling in deck_supervisor.py and deck_server.py."""

import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402


class TestDeckSupervisorLog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_sup_log_test_")
        os.chmod(self.tmpdir, 0o700)
        self.uid = os.getuid()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_log_path_is_verified_root_deck_log(self):
        self.assertEqual(deck_supervisor.LOG, "/root/deck/logs/deck.log")
        self.assertNotIn("/data/local/deck.log", deck_supervisor.LOG)

    def test_open_trusted_log_creates_0700_dir_and_0600_file(self):
        log_dir = os.path.join(self.tmpdir, "logs")
        log_path = os.path.join(log_dir, "deck.log")

        with deck_supervisor.open_trusted_log(log_path, expected_uid=self.uid) as fh:
            fh.write("[SUP] ok\n")

        self.assertEqual(stat.S_IMODE(os.lstat(log_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[SUP] ok\n")

    def test_open_trusted_log_rejects_non_root_by_default(self):
        if self.uid == 0:
            self.skipTest("test requires non-root uid")
        log_dir = os.path.join(self.tmpdir, "logs")
        os.makedirs(log_dir, mode=0o700)
        log_path = os.path.join(log_dir, "deck.log")
        with self.assertRaises(PermissionError):
            deck_supervisor.open_trusted_log(log_path)

    def test_open_trusted_log_rejects_symlink_log_and_protects_canary(self):
        canary_path = os.path.join(self.tmpdir, "protected_canary.txt")
        with open(canary_path, "w", encoding="utf-8") as fh:
            fh.write("CANARY_INTACT\n")
        os.chmod(canary_path, 0o600)

        log_dir = os.path.join(self.tmpdir, "logs")
        os.makedirs(log_dir, mode=0o700)
        log_path = os.path.join(log_dir, "deck.log")
        os.symlink(canary_path, log_path)

        with self.assertRaises(OSError):
            deck_supervisor.open_trusted_log(log_path, expected_uid=self.uid)

        with open(canary_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "CANARY_INTACT\n")

    def test_open_trusted_log_rejects_symlink_parent_dir(self):
        real_dir = os.path.join(self.tmpdir, "real_logs")
        os.makedirs(real_dir, mode=0o700)
        sym_dir = os.path.join(self.tmpdir, "sym_logs")
        os.symlink(real_dir, sym_dir)

        with self.assertRaises(PermissionError):
            deck_supervisor.open_trusted_log(
                os.path.join(sym_dir, "deck.log"), expected_uid=self.uid
            )

    def test_open_trusted_log_rejects_writable_dir_and_file(self):
        log_dir = os.path.join(self.tmpdir, "logs")
        os.makedirs(log_dir, mode=0o700)
        log_path = os.path.join(log_dir, "deck.log")
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("")
        os.chmod(log_path, 0o600)

        # Group-writable parent dir
        os.chmod(log_dir, 0o770)
        with self.assertRaises(PermissionError):
            deck_supervisor.open_trusted_log(log_path, expected_uid=self.uid)
        os.chmod(log_dir, 0o700)

        # World-writable log file
        os.chmod(log_path, 0o666)
        with self.assertRaises(PermissionError):
            deck_supervisor.open_trusted_log(log_path, expected_uid=self.uid)
        os.chmod(log_path, 0o600)

        # Group-writable log file
        os.chmod(log_path, 0o620)
        with self.assertRaises(PermissionError):
            deck_supervisor.open_trusted_log(log_path, expected_uid=self.uid)

    def test_run_once_symlink_canary_harness_leaves_canary_unchanged(self):
        """Acceptance-criteria verification: symlinked /data/local/deck.log or /root/deck/logs/deck.log never receives writes."""
        canary_path = os.path.join(self.tmpdir, "protected_canary.txt")
        with open(canary_path, "w", encoding="utf-8") as fh:
            fh.write("DO_NOT_MODIFY\n")
        os.chmod(canary_path, 0o600)

        # Case 1: /data/local/deck.log -> canary AND /root/deck/logs/deck.log -> canary
        legacy_dir = os.path.join(self.tmpdir, "data", "local")
        os.makedirs(legacy_dir, mode=0o700)
        os.symlink(canary_path, os.path.join(legacy_dir, "deck.log"))

        new_log_dir = os.path.join(self.tmpdir, "root", "deck", "logs")
        os.makedirs(new_log_dir, mode=0o700)
        new_log_path = os.path.join(new_log_dir, "deck.log")
        os.symlink(canary_path, new_log_path)

        fake_proc = mock.MagicMock()
        fake_proc.pid = 42424

        orig_log = deck_supervisor.LOG
        stderr_buf = io.StringIO()
        try:
            deck_supervisor.LOG = new_log_path
            with (
                mock.patch.object(deck_supervisor, "alive", return_value=False),
                mock.patch.object(deck_supervisor, "sntp"),
                mock.patch.object(deck_supervisor, "daily_export"),
                mock.patch.object(subprocess, "Popen", return_value=fake_proc) as mock_popen,
                mock.patch.object(sys, "stderr", stderr_buf),
            ):
                deck_supervisor.run_once(expected_uid=self.uid)
        finally:
            deck_supervisor.LOG = orig_log

        # Daemons were still relaunched, with stdout/stderr redirected to DEVNULL
        self.assertEqual(mock_popen.call_count, len(deck_supervisor.DAEMONS))
        for call in mock_popen.call_args_list:
            self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)

        with open(canary_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertNotIn("[SUP] relaunched", content)
        self.assertEqual(content, "DO_NOT_MODIFY\n")
        self.assertIn("REFUSED log", stderr_buf.getvalue())

    def test_persist_decode_writes_verified_log_snippet(self):
        service_sh = os.path.join(self.tmpdir, "service.sh")
        with open(service_sh, "w", encoding="utf-8") as fh:
            fh.write("#!/system/bin/sh\necho boot\n")

        orig_sp = deck_server.STAGE2_SERVICE_SH
        orig_tok = deck_server.AUTH_TOKEN
        try:
            deck_server.STAGE2_SERVICE_SH = service_sh
            deck_server.AUTH_TOKEN = "test-token-persist-decode"
            with mock.patch.object(deck_server, "evt"):
                res = deck_server.do_action(
                    {"action": "persist_decode"}, auth_token="test-token-persist-decode"
                )
        finally:
            deck_server.STAGE2_SERVICE_SH = orig_sp
            deck_server.AUTH_TOKEN = orig_tok

        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("updated"))
        with open(service_sh, "r", encoding="utf-8") as fh:
            updated = fh.read()
        self.assertNotIn("/data/local/deck.log", updated)
        self.assertIn("99-deck.sh", updated)
        self.assertIn("verify_chroot_paths", updated)
        self.assertIn("prepare_host_log", updated)
        self.assertIn("$HOST_LOG", updated)


if __name__ == "__main__":
    unittest.main()
