#!/usr/bin/env python3
"""Unit and integration tests for deck_cycle.py and hardened deck_server.py actions."""

import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_cycle  # noqa: E402
import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.commit()
    conn.close()


class TestDeckCycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_cycle_test_")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass

    def _write_dummy_daemon(self, name="dummy_daemon.py", ignore_sigterm=False):
        path = os.path.join(self.tmpdir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("import signal, time\n")
            if ignore_sigterm:
                fh.write("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n")
            fh.write("while True:\n    time.sleep(0.2)\n")
        return path

    def test_missing_or_empty_args_prints_usage_and_exits_nonzero_without_traceback(self):
        script = os.path.join(DECK_DIR, "deck_cycle.py")
        for extra_args in ([], [""], ["   "]):
            res = subprocess.run(
                [sys.executable, script] + extra_args,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Usage:", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

    def test_no_matching_process_exits_nonzero(self):
        script = os.path.join(DECK_DIR, "deck_cycle.py")
        res = subprocess.run(
            [sys.executable, script, "/nonexistent/path/never_running_daemon.py"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("NO MATCH", res.stderr)

    def test_matches_target_token_parsing(self):
        target = "/root/deck/lte_decode.py"
        self.assertTrue(deck_cycle.matches_target(["/usr/bin/python3", "-u", target], target))
        self.assertTrue(deck_cycle.matches_target(["/usr/bin/python3", target], target))
        self.assertTrue(deck_cycle.matches_target(["/usr/bin/python3", "-u", target, "--once"], target))
        self.assertTrue(deck_cycle.matches_target(["python3.12", "-W", "ignore", target, "--once"], target))
        self.assertTrue(deck_cycle.matches_target(["/usr/bin/python3", "-uB", target], target))
        # Exclusions
        self.assertFalse(deck_cycle.matches_target(["sh", "-c", f"/usr/bin/python3 -u {target}"], target))
        self.assertFalse(deck_cycle.matches_target(["/bin/sh", "-c", target], target))
        self.assertFalse(deck_cycle.matches_target(["/usr/bin/python3", "/root/deck/deck_cycle.py", target], target))
        self.assertFalse(deck_cycle.matches_target(["/usr/bin/python3", "-c", f"print('{target}')"], target))
        self.assertFalse(deck_cycle.matches_target(["/usr/bin/python3", "-m", "http.server", target], target))
        self.assertFalse(deck_cycle.matches_target(["/usr/bin/python3", target + ".bak"], target))

    def test_stops_python_daemon_without_u_and_with_extra_args(self):
        daemon = self._write_dummy_daemon("lte_decode.py")
        p1 = subprocess.Popen([sys.executable, daemon])
        p2 = subprocess.Popen([sys.executable, "-u", daemon, "--once", "--verbose"])
        self.procs.extend([p1, p2])
        time.sleep(0.2)

        res = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_cycle.py"), daemon],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(f"STOPPED {daemon} pid={p1.pid}", res.stdout)
        self.assertIn(f"STOPPED {daemon} pid={p2.pid}", res.stdout)
        p1.wait(timeout=2)
        p2.wait(timeout=2)
        self.assertIsNotNone(p1.poll())
        self.assertIsNotNone(p2.poll())

    def test_ignores_sh_wrapper_and_stops_only_python_daemon(self):
        daemon = self._write_dummy_daemon("rf_collector.py")
        wrapper = subprocess.Popen(["/bin/sh", "-c", f"sleep 30 # {daemon}"])
        target_proc = subprocess.Popen([sys.executable, daemon, "--once"])
        self.procs.extend([wrapper, target_proc])
        time.sleep(0.2)

        res = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_cycle.py"), daemon],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        target_proc.wait(timeout=2)
        self.assertIsNotNone(target_proc.poll())
        self.assertIsNone(wrapper.poll(), "sh -c wrapper should not have been killed")

    def test_escalates_to_sigkill_when_sigterm_ignored(self):
        daemon = self._write_dummy_daemon("stubborn_daemon.py", ignore_sigterm=True)
        proc = subprocess.Popen([sys.executable, daemon])
        self.procs.append(proc)
        time.sleep(0.2)

        env = dict(os.environ)
        env["DECK_CYCLE_TERM_TIMEOUT"] = "0.25"
        env["DECK_CYCLE_KILL_TIMEOUT"] = "2.0"
        res = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_cycle.py"), daemon],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("SIGKILL", res.stdout)
        proc.wait(timeout=2)
        self.assertEqual(proc.returncode, -signal.SIGKILL)


class TestDeckServerLifecycleActions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_server_lc_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "lifecycle-test-token-abcdef0123456789"
        self.state_file = os.path.join(self.tmpdir, "persist_decode.json")

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_persist = deck_server.PERSIST_DECODE_STATE

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.PERSIST_DECODE_STATE = self.state_file

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.PERSIST_DECODE_STATE = self._orig_persist

    def _post_action(self, payload):
        req = urllib.request.Request(
            self.base_url + "/api/action",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_restart_chroot_returns_200_and_launches_detached_deck_cycle(self):
        with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen:
            status, body = self._post_action({"action": "restart_chroot"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        kwargs = mock_popen.call_args[1]
        self.assertTrue(kwargs.get("start_new_session"))
        joined = " ".join(cmd)
        self.assertIn("deck_cycle.py", joined)
        self.assertIn("deck_server.py", joined)
        self.assertNotIn("/data/adb", joined)
        self.assertNotIn("pkill", joined)

    def test_persist_decode_records_chroot_local_state_idempotently(self):
        status1, body1 = self._post_action({"action": "persist_decode"})
        self.assertEqual(status1, 200)
        self.assertTrue(body1.get("ok"))
        self.assertTrue(body1.get("updated"))
        self.assertEqual(body1.get("state_file"), self.state_file)
        self.assertTrue(os.path.isfile(self.state_file))
        mode = stat.S_IMODE(os.stat(self.state_file).st_mode)
        self.assertEqual(mode, 0o600)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertTrue(data["enabled"])
        self.assertEqual(data["daemon"], "/root/deck/lte_decode.py")

        status2, body2 = self._post_action({"action": "persist_decode"})
        self.assertEqual(status2, 200)
        self.assertTrue(body2.get("ok"))
        self.assertFalse(body2.get("updated"))

    def test_no_unmounted_adb_or_pkill_in_restart_or_persist_source(self):
        with open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/data/adb/modules/tb-x704v-edge/chroot-up.sh", src)
        self.assertNotIn("/data/adb/modules/tb-x704v-stage2/service.sh", src)
        self.assertNotIn("pkill -f deck_server", src)
        self.assertNotIn("/data/local/deck.log", src)


if __name__ == "__main__":
    unittest.main()
