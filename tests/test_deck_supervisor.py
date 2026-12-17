#!/usr/bin/env python3
"""Unit tests for deck/deck_supervisor.py process checks, token reading, and single-pass supervision."""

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

import deck_supervisor  # noqa: E402


class TestDeckSupervisor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_deck_supervisor_")
        self.proc_dir = os.path.join(self.tmpdir, "proc")
        os.makedirs(self.proc_dir, exist_ok=True)
        self._orig = {
            "DECK": deck_supervisor.DECK,
            "LOG": deck_supervisor.LOG,
            "PROC": deck_supervisor.PROC,
            "DAEMONS": list(deck_supervisor.DAEMONS),
            "last_sntp": deck_supervisor.last_sntp,
            "last_export_day": deck_supervisor.last_export_day,
        }
        deck_supervisor.DECK = self.tmpdir
        deck_supervisor.LOG = os.path.join(self.tmpdir, "deck.log")
        deck_supervisor.PROC = self.proc_dir
        deck_supervisor.last_sntp = 0.0
        deck_supervisor.last_export_day = None

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_supervisor, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add_proc(self, pid, cmdline_bytes):
        pdir = os.path.join(self.proc_dir, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(cmdline_bytes)

    def test_alive_matches_real_python_and_ignores_sh_wrappers(self):
        self._add_proc(100, b"/usr/bin/python3\x00-u\x00/root/deck/deck_server.py\x00")
        self._add_proc(101, b"/bin/sh\x00-c\x00/usr/bin/python3 -u /root/deck/rf_collector.py\x00")
        os.makedirs(os.path.join(self.proc_dir, "self_non_digit"), exist_ok=True)

        self.assertTrue(deck_supervisor.alive("/root/deck/deck_server.py"))
        self.assertFalse(deck_supervisor.alive("/root/deck/rf_collector.py"))
        self.assertFalse(deck_supervisor.alive("/root/deck/lte_decode.py"))

    def test_read_deck_token_precedence(self):
        tok_file = os.path.join(self.tmpdir, "deck_token")
        with open(tok_file, "w", encoding="utf-8") as fh:
            fh.write("file-token-123\n")

        custom_file = os.path.join(self.tmpdir, "custom_token")
        with open(custom_file, "w", encoding="utf-8") as fh:
            fh.write("custom-token-456\n")

        with mock.patch.dict(os.environ, {"DECK_AUTH_TOKEN": "env-token-789"}, clear=False):
            self.assertEqual(deck_supervisor._read_deck_token(), "env-token-789")

        env_no_tok = {k: v for k, v in os.environ.items() if k not in ("DECK_AUTH_TOKEN", "DECK_TOKEN_FILE")}
        with mock.patch.dict(os.environ, {**env_no_tok, "DECK_TOKEN_FILE": custom_file}, clear=True):
            self.assertEqual(deck_supervisor._read_deck_token(), "custom-token-456")

        with mock.patch.dict(os.environ, env_no_tok, clear=True):
            self.assertEqual(deck_supervisor._read_deck_token(), "file-token-123")

        os.unlink(tok_file)
        with mock.patch.dict(os.environ, env_no_tok, clear=True):
            self.assertEqual(deck_supervisor._read_deck_token(), "")

    def test_daily_export_sends_bearer_token_and_swallows_errors(self):
        fake_resp = mock.Mock()
        fake_resp.read.return_value = b'{"ok":true}'

        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok-xyz"), \
                mock.patch.object(deck_supervisor.urllib.request, "urlopen", return_value=fake_resp) as m_open:
            deck_supervisor.daily_export()

        req = m_open.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:8400/api/action")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b'{"action":"export"}')
        self.assertEqual(req.get_header("Authorization"), "Bearer tok-xyz")

        # Without token, no Authorization header
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value=""), \
                mock.patch.object(deck_supervisor.urllib.request, "urlopen", return_value=fake_resp) as m_open2:
            deck_supervisor.daily_export()
        req2 = m_open2.call_args[0][0]
        self.assertIsNone(req2.get_header("Authorization"))

        # Errors are swallowed
        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value="tok"), \
                mock.patch.object(deck_supervisor.urllib.request, "urlopen", side_effect=OSError("down")):
            deck_supervisor.daily_export()

    def test_supervise_once_relaunches_dead_daemons_and_schedules_tasks(self):
        deck_supervisor.DAEMONS = ["/root/deck/deck_server.py", "/root/deck/rf_watchdog.py"]
        self._add_proc(200, b"/usr/bin/python3\x00-u\x00/root/deck/deck_server.py\x00")

        fake_proc = mock.Mock(pid=4321)

        def fake_strftime(fmt):
            return "20261217" if fmt == "%Y%m%d" else "0005"

        with mock.patch.object(deck_supervisor.subprocess, "Popen", return_value=fake_proc) as m_popen, \
                mock.patch.object(deck_supervisor, "sntp") as m_sntp, \
                mock.patch.object(deck_supervisor, "daily_export") as m_export, \
                mock.patch.object(deck_supervisor.time, "time", return_value=5000.0), \
                mock.patch.object(deck_supervisor.time, "strftime", side_effect=fake_strftime):
            deck_supervisor.supervise_once()
            # Second pass immediately after should not re-trigger sntp or daily_export
            deck_supervisor.supervise_once()

        self.assertEqual(m_popen.call_count, 2)
        self.assertEqual(m_popen.call_args_list[0][0][0], ["/usr/bin/python3", "-u", "/root/deck/rf_watchdog.py"])
        self.assertEqual(m_sntp.call_count, 1)
        self.assertEqual(m_export.call_count, 1)

        with open(deck_supervisor.LOG, encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] relaunched /root/deck/rf_watchdog.py pid=4321", log_text)


if __name__ == "__main__":
    unittest.main()
