#!/usr/bin/env python3
"""Unit tests for deck/deck_supervisor.py clean-chroot logging and offline-first SNTP gating."""

import os
import shutil
import socket
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_supervisor  # noqa: E402


class TestDeckSupervisor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_supervisor_test_")
        self._orig_log = deck_supervisor.LOG
        self._orig_log_dir = deck_supervisor.LOG_DIR
        self._orig_daemons = list(deck_supervisor.DAEMONS)
        self._orig_last_sntp = deck_supervisor.last_sntp
        self._orig_last_export_day = deck_supervisor.last_export_day

    def tearDown(self):
        deck_supervisor.LOG = self._orig_log
        deck_supervisor.LOG_DIR = self._orig_log_dir
        deck_supervisor.DAEMONS = self._orig_daemons
        deck_supervisor.last_sntp = self._orig_last_sntp
        deck_supervisor.last_export_day = self._orig_last_export_day
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_log_path_is_inside_chroot_root_deck_logs(self):
        self.assertEqual(deck_supervisor.LOG_DIR, "/root/deck/logs")
        self.assertEqual(deck_supervisor.LOG, "/root/deck/logs/deck.log")

    def test_open_log_creates_missing_log_dir_with_mode_0700(self):
        log_dir = os.path.join(self.tmpdir, "root", "deck", "logs")
        log_path = os.path.join(log_dir, "deck.log")
        self.assertFalse(os.path.exists(log_dir))

        with deck_supervisor.open_log(log_path) as lf:
            lf.write("[SUP] clean chroot boot\n")

        self.assertTrue(os.path.isdir(log_dir))
        self.assertEqual(stat.S_IMODE(os.stat(log_dir).st_mode), 0o700)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[SUP] clean chroot boot\n")

    def test_open_log_rejects_symlinked_log_file(self):
        log_dir = os.path.join(self.tmpdir, "logs")
        os.makedirs(log_dir, mode=0o700)
        target = os.path.join(self.tmpdir, "outside.log")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("original\n")
        sym_log = os.path.join(log_dir, "deck.log")
        os.symlink(target, sym_log)

        with self.assertRaises(PermissionError):
            deck_supervisor.open_log(sym_log)

        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "original\n")

    def test_open_log_rejects_dangling_symlink_log_file(self):
        log_dir = os.path.join(self.tmpdir, "logs")
        os.makedirs(log_dir, mode=0o700)
        missing_target = os.path.join(self.tmpdir, "does_not_exist.log")
        sym_log = os.path.join(log_dir, "deck.log")
        os.symlink(missing_target, sym_log)

        with self.assertRaises(PermissionError):
            deck_supervisor.open_log(sym_log)

        self.assertFalse(os.path.exists(missing_target))

    def test_open_log_rejects_symlinked_log_directory(self):
        real_dir = os.path.join(self.tmpdir, "real_logs")
        os.makedirs(real_dir, mode=0o700)
        sym_dir = os.path.join(self.tmpdir, "logs")
        os.symlink(real_dir, sym_dir)

        with self.assertRaises(PermissionError):
            deck_supervisor.open_log(os.path.join(sym_dir, "deck.log"))

    def test_sntp_disabled_by_default_makes_zero_socket_calls(self):
        for env_val in (None, "", "0", "false", "true"):
            env = {} if env_val is None else {"DECK_ENABLE_SNTP": env_val}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(socket, "socket", side_effect=AssertionError("socket must not be called")):
                    self.assertFalse(deck_supervisor.sntp_enabled())
                    self.assertFalse(deck_supervisor.sntp())

    def test_sntp_enabled_when_explicit_env_set(self):
        fake_sock = mock.MagicMock()
        # 84 bytes with NTP timestamp field at bytes 40..84 (11 unsigned ints)
        fake_sock.recv.return_value = b"\x00" * 84
        with mock.patch.dict(os.environ, {"DECK_ENABLE_SNTP": "1"}, clear=True):
            with mock.patch.object(socket, "socket", return_value=fake_sock) as sock_ctor:
                with mock.patch.object(deck_supervisor.subprocess, "call") as date_call:
                    log_path = os.path.join(self.tmpdir, "logs", "deck.log")
                    deck_supervisor.LOG = log_path
                    result = deck_supervisor.sntp()

        self.assertTrue(result)
        sock_ctor.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        fake_sock.sendto.assert_called_once_with(b"\x1b" + 47 * b"\0", ("129.6.1.1", 123))
        fake_sock.close.assert_called_once()
        date_call.assert_called_once()

    def test_supervise_once_logs_to_clean_chroot_and_skips_sntp_by_default(self):
        log_path = os.path.join(self.tmpdir, "chroot_logs", "deck.log")
        deck_supervisor.LOG = log_path
        deck_supervisor.DAEMONS = ["/root/deck/deck_server.py"]
        deck_supervisor.last_sntp = 0.0

        fake_proc = mock.MagicMock()
        fake_proc.pid = 1337

        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(deck_supervisor, "alive", return_value=False):
                with mock.patch.object(deck_supervisor.subprocess, "Popen", return_value=fake_proc) as popen_mock:
                    with mock.patch.object(deck_supervisor, "sntp") as sntp_mock:
                        with mock.patch.object(deck_supervisor, "daily_export"):
                            deck_supervisor.supervise_once(now=5000.0)

        popen_mock.assert_called_once()
        sntp_mock.assert_not_called()
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(log_path)).st_mode), 0o700)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertIn("[SUP] relaunched /root/deck/deck_server.py pid=1337\n", fh.read())

    def test_supervise_once_calls_sntp_when_opted_in(self):
        deck_supervisor.DAEMONS = []
        deck_supervisor.last_sntp = 0.0

        with mock.patch.dict(os.environ, {"DECK_ENABLE_SNTP": "1"}, clear=True):
            with mock.patch.object(deck_supervisor, "sntp") as sntp_mock:
                with mock.patch.object(deck_supervisor, "daily_export"):
                    deck_supervisor.supervise_once(now=5000.0)

        sntp_mock.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
