#!/usr/bin/env python3
"""Tests for cooperative SIGTERM shutdown in lte_watch.py and talk_ptt.py,
and bounded process-group escalation in deck_cycle.py.
"""

import fcntl
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_cycle  # noqa: E402
import lte_watch  # noqa: E402
import talk_ptt  # noqa: E402


def _wait_for(predicate, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class TestLteWatchSigterm(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_lte_watch_sigterm_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sigterm_stops_qcsuper_unlinks_socket_closes_diag_and_exits_zero(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        sock_dir = os.path.join(self.tmpdir, "run_lte_watch")
        sock_path = os.path.join(sock_dir, "diag.sock")
        qcs_dir = os.path.join(self.tmpdir, "qcs")
        os.makedirs(qcs_dir, exist_ok=True)
        child_pid_file = os.path.join(self.tmpdir, "qcsuper.pid")
        child_sig_file = os.path.join(self.tmpdir, "qcsuper.sig")

        # Fake qcsuper.py that writes its PID and exits cleanly on SIGTERM
        fake_qcs = os.path.join(qcs_dir, "qcsuper.py")
        with open(fake_qcs, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, sys, time\n"
                "def _on_term(signum, _frame):\n"
                "    with open(%r, 'w') as f:\n"
                "        f.write(str(signum))\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, _on_term)\n"
                "with open(%r, 'w') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "while True:\n"
                "    time.sleep(0.1)\n" % (child_sig_file, child_pid_file)
            )

        dev_sock, bridge_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        dev_sock.settimeout(2.0)
        os.set_inheritable(bridge_sock.fileno(), True)

        runner = (
            "import os, sys\n"
            "sys.path.insert(0, %r)\n"
            "import lte_watch\n"
            "lte_watch.RING = %r\n"
            "lte_watch.STATE = %r\n"
            "lte_watch.SOCK_DIR = %r\n"
            "lte_watch.SOCK_PATH = %r\n"
            "lte_watch.QCS = %r\n"
            "lte_watch.ALLOWED_UID = os.geteuid()\n"
            "lte_watch.sim_state = lambda: 'ABSENT'\n"
            "lte_watch.open_diag = lambda stop_event=None: %d\n"
            "lte_watch.main()\n"
            % (
                LTE_DIR,
                ring_dir,
                state_path,
                sock_dir,
                sock_path,
                qcs_dir,
                bridge_sock.fileno(),
            )
        )

        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", runner],
            pass_fds=(bridge_sock.fileno(),),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        # Close parent's copy of bridge_sock so EOF on dev_sock proves child closed it
        bridge_sock.close()

        try:
            self.assertTrue(
                _wait_for(
                    lambda: os.path.exists(sock_path) and os.path.exists(child_pid_file),
                    timeout=5.0,
                ),
                "lte_watch did not start bridge and qcsuper child in time",
            )
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            self.assertTrue(deck_cycle._pid_alive(child_pid))

            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=6.0)
            elapsed = time.monotonic() - t0

            self.assertEqual(rc, 0, "lte_watch should exit 0 on SIGTERM")
            self.assertLess(elapsed, 6.0)
            self.assertFalse(
                os.path.lexists(sock_path),
                "diag.sock must be unlinked before exit",
            )
            self.assertTrue(
                _wait_for(lambda: not deck_cycle._pid_alive(child_pid), timeout=2.0),
                "qcsuper child process was orphaned",
            )
            self.assertTrue(os.path.exists(child_sig_file))
            with open(child_sig_file, "r", encoding="utf-8") as fh:
                self.assertEqual(int(fh.read().strip()), signal.SIGTERM)

            # Peer end of diag socketpair must see EOF because lte_watch closed fd
            self.assertEqual(dev_sock.recv(16), b"")

            with open(state_path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertFalse(saved["diag_open"])
            self.assertEqual(saved["status"], "STOPPED")
        finally:
            dev_sock.close()
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


class TestTalkPttSigterm(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_talk_ptt_sigterm_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sigterm_during_active_recording_finalizes_wav_logs_and_unlocks_alsa(self):
        lock_path = os.path.join(self.tmpdir, "talk_ptt.lock")
        alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_dir = os.path.join(self.tmpdir, "talk")
        talk_jsonl = os.path.join(self.tmpdir, "talk.jsonl")
        alerts_jsonl = os.path.join(self.tmpdir, "alerts.jsonl")
        event_fifo = os.path.join(self.tmpdir, "event1")
        os.mkfifo(event_fifo)

        tinycap_pid_file = os.path.join(self.tmpdir, "tinycap.pid")
        tinycap_sig_file = os.path.join(self.tmpdir, "tinycap.sig")
        fake_tinycap = os.path.join(self.tmpdir, "tinycap")
        with open(fake_tinycap, "w", encoding="utf-8") as fh:
            fh.write(
                "#!%s\n"
                "import os, signal, sys, time\n"
                "wav_path = sys.argv[1]\n"
                "def _on_int(signum, _frame):\n"
                "    with open(wav_path, 'wb') as wf:\n"
                "        wf.write(b'RIFF\\x24\\x00\\x00\\x00WAVEfmt_test_audio_data')\n"
                "        wf.flush()\n"
                "        os.fsync(wf.fileno())\n"
                "    with open(%r, 'w') as sf:\n"
                "        sf.write(str(signum))\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGINT, _on_int)\n"
                "with open(wav_path, 'wb') as wf:\n"
                "    wf.write(b'PARTIAL')\n"
                "with open(%r, 'w') as pf:\n"
                "    pf.write(str(os.getpid()))\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
                % (sys.executable, tinycap_sig_file, tinycap_pid_file)
            )
        os.chmod(fake_tinycap, stat.S_IRWXU)

        runner = (
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import talk_ptt\n"
            "talk_ptt.LOCK = %r\n"
            "talk_ptt.ALSA_LOCK = %r\n"
            "talk_ptt.TALK_DIR = %r\n"
            "talk_ptt.TALK_JSONL = %r\n"
            "talk_ptt.ALERTS = %r\n"
            "talk_ptt.TINYCAP = %r\n"
            "talk_ptt.INPUT_NODES = (%r,)\n"
            "talk_ptt.main()\n"
            % (
                DECK_DIR,
                lock_path,
                alsa_lock,
                talk_dir,
                talk_jsonl,
                alerts_jsonl,
                fake_tinycap,
                event_fifo,
            )
        )

        # Open write end of FIFO in non-blocking mode after reader opens it,
        # or open read+write fd in parent so open_node(O_RDONLY|O_NONBLOCK) succeeds.
        fifo_rw = os.open(event_fifo, os.O_RDWR | os.O_NONBLOCK)
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", runner],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            self.assertTrue(
                _wait_for(lambda: os.path.exists(talk_jsonl), timeout=5.0),
                "talk_ptt did not initialize",
            )
            # Send touchscreen finger-down event (typ=3 EV_ABS, code=57 TRACKING_ID, val=1)
            ev_bytes = struct.pack("<qqHHi", int(time.time()), 0, 3, talk_ptt.TRACKING_ID, 1)
            os.write(fifo_rw, ev_bytes)

            self.assertTrue(
                _wait_for(lambda: os.path.exists(tinycap_pid_file), timeout=5.0),
                "fake tinycap was not started on PTT trigger",
            )
            with open(tinycap_pid_file, "r", encoding="utf-8") as fh:
                tinycap_pid = int(fh.read().strip())
            self.assertTrue(deck_cycle._pid_alive(tinycap_pid))

            # Confirm ALSA lock is held while recording
            with open(alsa_lock, "r+", encoding="utf-8") as afh:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(afh, fcntl.LOCK_EX | fcntl.LOCK_NB)

            # Send SIGTERM during active recording
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=6.0)
            self.assertEqual(rc, 0, "talk_ptt should exit 0 on SIGTERM")

            # tinycap must have received SIGINT and exited
            self.assertTrue(
                _wait_for(lambda: not deck_cycle._pid_alive(tinycap_pid), timeout=2.0),
                "tinycap process was orphaned",
            )
            self.assertTrue(os.path.exists(tinycap_sig_file))
            with open(tinycap_sig_file, "r", encoding="utf-8") as fh:
                self.assertEqual(int(fh.read().strip()), signal.SIGINT)

            # ALSA lock must now be released
            with open(alsa_lock, "r+", encoding="utf-8") as afh:
                fcntl.flock(afh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(afh, fcntl.LOCK_UN)

            # Verify WAV file was finalized and talk.jsonl + alerts.jsonl were appended
            with open(talk_jsonl, "r", encoding="utf-8") as fh:
                talk_records = [json.loads(line) for line in fh if line.strip()]
            talk_entries = [r for r in talk_records if r.get("type") == "talk"]
            self.assertEqual(len(talk_entries), 1)
            rec = talk_entries[0]
            self.assertEqual(rec["why"], "sigterm")
            self.assertTrue(os.path.exists(rec["wav"]))
            with open(rec["wav"], "rb") as wf:
                wav_data = wf.read()
            self.assertTrue(wav_data.startswith(b"RIFF"))
            self.assertEqual(rec["wav_bytes"], len(wav_data))

            with open(alerts_jsonl, "r", encoding="utf-8") as fh:
                alert_records = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(alert_records), 1)
            self.assertIn("sigterm", alert_records[0]["detail"])
        finally:
            os.close(fifo_rw)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


class TestDeckCycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_deck_cycle_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_timeout_budget_shorter_than_supervisor_relaunch_window(self):
        total_budget = (
            deck_cycle.GRACE_TIMEOUT_S
            + deck_cycle.PG_TERM_TIMEOUT_S
            + deck_cycle.KILL_TIMEOUT_S
        )
        self.assertLess(total_budget, 20.0)

    def test_responsive_daemon_exits_cleanly_without_sigkill(self):
        script = os.path.join(self.tmpdir, "responsive_daemon.py")
        ready_file = os.path.join(self.tmpdir, "ready")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "import signal, sys, time\n"
                "stop = False\n"
                "def _on_term(_s, _f):\n"
                "    global stop\n"
                "    stop = True\n"
                "signal.signal(signal.SIGTERM, _on_term)\n"
                "open(%r, 'w').write('ok')\n"
                "while not stop:\n"
                "    time.sleep(0.05)\n"
                "time.sleep(0.1)\n"
                "sys.exit(0)\n" % ready_file
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", script],
            start_new_session=True,
        )
        try:
            self.assertTrue(_wait_for(lambda: os.path.exists(ready_file), timeout=3.0))
            results = deck_cycle.cycle_daemon(
                script,
                grace_timeout=3.0,
                pg_term_timeout=1.0,
                kill_timeout=1.0,
                poll_interval=0.05,
                python_bin=sys.executable,
            )
            self.assertEqual(results, [(proc.pid, "sigterm")])
            self.assertEqual(proc.wait(timeout=2.0), 0)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)

    def test_unresponsive_daemon_with_child_escalates_to_pg_sigkill(self):
        script = os.path.join(self.tmpdir, "wedged_daemon.py")
        child_script = os.path.join(self.tmpdir, "wedged_child.py")
        child_pid_file = os.path.join(self.tmpdir, "child.pid")
        with open(child_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "with open(%r, 'w') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "while True:\n"
                "    time.sleep(0.1)\n" % child_pid_file
            )
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "subprocess.Popen([sys.executable, %r])\n"
                "while True:\n"
                "    time.sleep(0.1)\n" % child_script
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", script],
            start_new_session=True,
        )
        child_pid = None
        try:
            self.assertTrue(_wait_for(lambda: os.path.exists(child_pid_file), timeout=3.0))
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            self.assertTrue(deck_cycle._pid_alive(proc.pid))
            self.assertTrue(deck_cycle._pid_alive(child_pid))
            self.assertEqual(os.getpgid(proc.pid), proc.pid)
            self.assertEqual(os.getpgid(child_pid), proc.pid)

            outcome = deck_cycle.stop_daemon(
                proc.pid,
                grace_timeout=0.4,
                pg_term_timeout=0.3,
                kill_timeout=1.5,
                poll_interval=0.05,
            )
            self.assertEqual(outcome, "pg_sigkill")
            proc.wait(timeout=2.0)
            self.assertFalse(deck_cycle._pid_alive(proc.pid))
            self.assertTrue(
                _wait_for(lambda: not deck_cycle._pid_alive(child_pid), timeout=2.0),
                "Child process in wedged daemon's process group survived SIGKILL",
            )
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
            if child_pid is not None and deck_cycle._pid_alive(child_pid):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_orphaned_child_cleaned_up_by_pg_sigterm(self):
        script = os.path.join(self.tmpdir, "parent_exits_daemon.py")
        child_script = os.path.join(self.tmpdir, "orphan_child.py")
        child_pid_file = os.path.join(self.tmpdir, "orphan_child.pid")
        with open(child_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda _s, _f: sys.exit(0))\n"
                "with open(%r, 'w') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "while True:\n"
                "    time.sleep(0.1)\n" % child_pid_file
            )
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, %r])\n"
                "while True:\n"
                "    time.sleep(0.1)\n" % child_script
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", script],
            start_new_session=True,
        )
        child_pid = None
        try:
            self.assertTrue(_wait_for(lambda: os.path.exists(child_pid_file), timeout=3.0))
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            self.assertEqual(os.getpgid(child_pid), proc.pid)

            outcome = deck_cycle.stop_daemon(
                proc.pid,
                grace_timeout=0.4,
                pg_term_timeout=1.5,
                kill_timeout=1.0,
                poll_interval=0.05,
            )
            self.assertEqual(outcome, "pg_sigterm")
            proc.wait(timeout=2.0)
            self.assertTrue(
                _wait_for(lambda: not deck_cycle._pid_alive(child_pid), timeout=2.0),
                "Orphaned child survived process-group SIGTERM",
            )
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
            if child_pid is not None and deck_cycle._pid_alive(child_pid):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_pgid_guard_never_signals_shared_or_own_process_group(self):
        fake_pid = 42424
        own_pgid = 9999

        # Case 1: pid is NOT a process group leader (os.getpgid(pid) != pid)
        with mock.patch.object(os, "getpgrp", return_value=own_pgid), \
             mock.patch.object(os, "getpgid", return_value=12345), \
             mock.patch.object(os, "kill") as m_kill, \
             mock.patch.object(os, "killpg") as m_killpg, \
             mock.patch.object(deck_cycle, "_wait_until_gone", side_effect=[False, True]):
            outcome = deck_cycle.stop_daemon(fake_pid, grace_timeout=0.1, pg_term_timeout=0.1, kill_timeout=0.1)

        self.assertEqual(outcome, "sigkill")
        m_killpg.assert_not_called()
        self.assertEqual(
            m_kill.call_args_list,
            [mock.call(fake_pid, signal.SIGTERM), mock.call(fake_pid, signal.SIGKILL)],
        )

        # Case 2: pgid equals deck_cycle's own process group
        with mock.patch.object(os, "getpgrp", return_value=fake_pid), \
             mock.patch.object(os, "getpgid", return_value=fake_pid), \
             mock.patch.object(os, "kill") as m_kill, \
             mock.patch.object(os, "killpg") as m_killpg, \
             mock.patch.object(deck_cycle, "_wait_until_gone", side_effect=[False, True]):
            outcome = deck_cycle.stop_daemon(fake_pid, grace_timeout=0.1, pg_term_timeout=0.1, kill_timeout=0.1)

        self.assertEqual(outcome, "sigkill")
        m_killpg.assert_not_called()
        self.assertEqual(
            m_kill.call_args_list,
            [mock.call(fake_pid, signal.SIGTERM), mock.call(fake_pid, signal.SIGKILL)],
        )


if __name__ == "__main__":
    unittest.main()
