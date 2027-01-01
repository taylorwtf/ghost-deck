import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_cycle  # noqa: E402


def _make_fake_proc(root, procs):
    """Populate a fake /proc directory mapping pid_str -> list[str] argv or raw bytes."""
    for pid, spec in procs.items():
        pdir = os.path.join(root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        cmdline_path = os.path.join(pdir, "cmdline")
        if isinstance(spec, bytes):
            raw = spec
        else:
            raw = b"\x00".join(a.encode("utf-8") for a in spec) + b"\x00"
        with open(cmdline_path, "wb") as fh:
            fh.write(raw)


class TestDeckCycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.proc = os.path.join(self.tmpdir.name, "proc")
        os.makedirs(self.proc)

    def test_matches_unflagged_and_flagged_daemons(self):
        server_path = "/root/deck/deck_server.py"
        lab_path = "/root/deck/lab/wifi_motion_lab.py"
        _make_fake_proc(
            self.proc,
            {
                "101": ["/usr/bin/python3", "-u", server_path],
                "202": [
                    "/usr/bin/python3",
                    "-u",
                    lab_path,
                    "--transitions-only",
                ],
                "303": [
                    "/usr/bin/python3",
                    "-u",
                    lab_path,
                    "--transitions-only",
                    "--interval",
                    "5",
                ],
            },
        )

        killed = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            server_path,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [101])
        self.assertEqual(killed, [(101, signal.SIGTERM)])
        self.assertEqual(stdout.getvalue(), "STOPPED %s pid=101\n" % server_path)
        self.assertEqual(stderr.getvalue(), "")

        killed.clear()
        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            lab_path,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [202, 303])
        self.assertEqual(killed, [(202, signal.SIGTERM), (303, signal.SIGTERM)])
        self.assertEqual(
            stdout.getvalue(),
            "STOPPED %s pid=202\nSTOPPED %s pid=303\n" % (lab_path, lab_path),
        )
        self.assertEqual(stderr.getvalue(), "")

    def test_excludes_self_pid_and_shell_wrappers(self):
        target = "/root/deck/deck_server.py"
        _make_fake_proc(
            self.proc,
            {
                "400": ["/usr/bin/python3", "-u", target],
                "401": ["/bin/sh", "-c", "/usr/bin/python3 -u %s" % target],
                "402": ["sh", "-c", "exec /usr/bin/python3 -u %s" % target],
                "403": ["/usr/bin/python3", target],
                "404": ["/usr/local/bin/python3", "-u", target],
                "405": ["/usr/bin/python3", "-u", "/root/deck/deck_cycle.py", target],
                "406": ["/usr/bin/python3", "-u", target + ".bak"],
                "407": ["/usr/bin/python3", "-u", target],
            },
        )

        killed = []
        stdout = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=400,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            stdout=stdout,
            stderr=io.StringIO(),
        )
        self.assertEqual(stopped, [407])
        self.assertEqual(killed, [(407, signal.SIGTERM)])
        self.assertEqual(stdout.getvalue(), "STOPPED %s pid=407\n" % target)

    def test_skips_kernel_threads_non_numeric_and_non_utf8_cmdlines(self):
        target = "/root/deck/lab/wifi_motion_lab.py"
        _make_fake_proc(
            self.proc,
            {
                "10": b"",
                "11": b"\x00\x00",
                "12": b"/usr/bin/python3\x00-u\x00/root/deck/other.py\x00\xff\xfe\x00",
                "13": (
                    b"/usr/bin/python3\x00-u\x00"
                    + target.encode("utf-8")
                    + b"\x00--tag\x00\xff\xfe\x00"
                ),
            },
        )
        os.makedirs(os.path.join(self.proc, "self"), exist_ok=True)
        os.makedirs(os.path.join(self.proc, "99"), exist_ok=True)  # missing cmdline

        killed = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [13])
        self.assertEqual(killed, [(13, signal.SIGTERM)])
        self.assertEqual(stdout.getvalue(), "STOPPED %s pid=13\n" % target)
        self.assertEqual(stderr.getvalue(), "")

    def test_process_lookup_error_and_oserror_do_not_abort_loop(self):
        target = "/root/deck/rf_collector.py"
        _make_fake_proc(
            self.proc,
            {
                "501": ["/usr/bin/python3", "-u", target],
                "502": ["/usr/bin/python3", "-u", target],
                "503": ["/usr/bin/python3", "-u", target, "--verbose"],
            },
        )

        attempted = []

        def fake_kill(pid, sig):
            attempted.append((pid, sig))
            if pid == 501:
                raise ProcessLookupError("No such process")
            if pid == 502:
                raise PermissionError(1, "Operation not permitted")

        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=fake_kill,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(
            attempted,
            [
                (501, signal.SIGTERM),
                (502, signal.SIGTERM),
                (503, signal.SIGTERM),
            ],
        )
        self.assertEqual(stopped, [503])
        self.assertEqual(stdout.getvalue(), "STOPPED %s pid=503\n" % target)
        self.assertNotIn("501", stderr.getvalue())
        self.assertIn("502", stderr.getvalue())
        self.assertIn("Operation not permitted", stderr.getvalue())

    def test_main_invalid_arguments_exit_2_without_signaling(self):
        for bad_argv in ([], [""], ["/root/deck/a.py", "/root/deck/b.py"]):
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "cycle_daemon") as mock_cycle, mock.patch.object(
                sys, "stderr", stderr
            ):
                rc = deck_cycle.main(bad_argv, proc_root=self.proc)
            self.assertEqual(rc, 2, msg="expected exit 2 for argv=%r" % (bad_argv,))
            self.assertIn("usage:", stderr.getvalue())
            mock_cycle.assert_not_called()

    def test_cli_subprocess_missing_argument_exits_2(self):
        script = os.path.join(DECK_DIR, "deck_cycle.py")
        proc = subprocess.run(
            [sys.executable, script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("usage:", proc.stderr)

    def test_responsive_daemon_waits_for_clean_exit_without_sigkill(self):
        daemon_script = os.path.join(self.tmpdir.name, "responsive_daemon.py")
        ready_file = os.path.join(self.tmpdir.name, "responsive.ready")
        clean_file = os.path.join(self.tmpdir.name, "responsive.clean")
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import signal, sys, time\n"
                "running = True\n"
                "def _on_term(s, f):\n"
                "    global running\n"
                "    running = False\n"
                "signal.signal(signal.SIGTERM, _on_term)\n"
                f"with open({ready_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write('ready')\n"
                "while running:\n"
                "    time.sleep(0.02)\n"
                "time.sleep(0.15)\n"
                f"with open({clean_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write('clean')\n"
                "sys.exit(0)\n"
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", daemon_script],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(ready_file) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready_file), "responsive daemon did not start")

            kill_calls = []
            killpg_calls = []

            def _rec_kill(pid, sig):
                kill_calls.append((pid, sig))
                os.kill(pid, sig)

            def _rec_killpg(pgid, sig):
                killpg_calls.append((pgid, sig))
                os.killpg(pgid, sig)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    proc_root="/proc",
                    kill_fn=_rec_kill,
                    killpg_fn=_rec_killpg,
                    stdout=stdout,
                    stderr=stderr,
                    grace_timeout=3.0,
                    pgroup_term_timeout=1.0,
                    poll_interval=0.02,
                )

            rc = proc.wait(timeout=2.0)
            self.assertEqual(rc, 0)
            self.assertEqual(stopped, [proc.pid])
            self.assertEqual(kill_calls, [(proc.pid, signal.SIGTERM)])
            self.assertEqual(killpg_calls, [])
            self.assertTrue(os.path.exists(clean_file), "daemon did not complete graceful cleanup")
            self.assertEqual(stderr.getvalue(), "")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=2.0)

    def test_unresponsive_daemon_in_own_session_escalates_to_pgroup_sigkill(self):
        daemon_script = os.path.join(self.tmpdir.name, "wedged_daemon.py")
        child_script = os.path.join(self.tmpdir.name, "wedged_child.py")
        child_pid_file = os.path.join(self.tmpdir.name, "wedged_child.pid")
        with open(child_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"with open({child_pid_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            )
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"subprocess.Popen([sys.executable, {child_script!r}])\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", daemon_script],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_pid = None
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(child_pid_file) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(child_pid_file), "wedged child did not start")
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())

            kill_calls = []
            killpg_calls = []

            def _rec_kill(pid, sig):
                kill_calls.append((pid, sig))
                os.kill(pid, sig)

            def _rec_killpg(pgid, sig):
                killpg_calls.append((pgid, sig))
                os.killpg(pgid, sig)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    proc_root="/proc",
                    kill_fn=_rec_kill,
                    killpg_fn=_rec_killpg,
                    stdout=stdout,
                    stderr=stderr,
                    grace_timeout=0.25,
                    pgroup_term_timeout=0.2,
                    poll_interval=0.02,
                )

            proc.wait(timeout=2.0)
            self.assertEqual(stopped, [proc.pid])
            self.assertEqual(kill_calls, [(proc.pid, signal.SIGTERM)])
            self.assertEqual(
                killpg_calls,
                [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)],
            )
            self.assertEqual(stderr.getvalue(), "")

            # Confirm child process was terminated along with the wedged parent
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.02)
                except ProcessLookupError:
                    break
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=2.0)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_orphaned_child_in_dedicated_pgroup_triggers_pgroup_escalation(self):
        daemon_script = os.path.join(self.tmpdir.name, "orphan_maker.py")
        child_script = os.path.join(self.tmpdir.name, "orphan_child.py")
        child_pid_file = os.path.join(self.tmpdir.name, "orphan_child.pid")
        with open(child_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"with open({child_pid_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            )
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, {child_script!r}])\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
            )

        proc = subprocess.Popen(
            [sys.executable, "-u", daemon_script],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_pid = None
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(child_pid_file) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(child_pid_file), "orphan child did not start")
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())

            killpg_calls = []

            def _rec_killpg(pgid, sig):
                killpg_calls.append((pgid, sig))
                os.killpg(pgid, sig)

            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    proc_root="/proc",
                    killpg_fn=_rec_killpg,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                    grace_timeout=0.25,
                    pgroup_term_timeout=0.2,
                    poll_interval=0.02,
                )

            proc.wait(timeout=2.0)
            self.assertEqual(stopped, [proc.pid])
            self.assertEqual(
                killpg_calls,
                [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)],
            )

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.02)
                except ProcessLookupError:
                    break
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=2.0)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_shared_pgroup_daemon_never_calls_killpg(self):
        target = "/root/deck/talk_ptt.py"
        _make_fake_proc(self.proc, {"200": ["/usr/bin/python3", "-u", target]})

        kill_calls = []
        killpg_calls = []
        alive = {"200": True}

        def fake_kill(pid, sig):
            kill_calls.append((pid, sig))
            if sig == signal.SIGKILL:
                alive[str(pid)] = False

        def fake_killpg(pgid, sig):
            killpg_calls.append((pgid, sig))

        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=999,
            kill_fn=fake_kill,
            killpg_fn=fake_killpg,
            getpgid_fn=lambda pid: 100,  # shared pgroup != pid
            is_alive_fn=lambda pid, _own_pg: alive[str(pid)],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            grace_timeout=0.05,
            pgroup_term_timeout=0.05,
            poll_interval=0.01,
        )
        self.assertEqual(stopped, [200])
        self.assertEqual(kill_calls, [(200, signal.SIGTERM), (200, signal.SIGKILL)])
        self.assertEqual(killpg_calls, [])

    def test_never_signals_own_process_group(self):
        target = "/root/deck/lte/lte_watch.py"
        _make_fake_proc(self.proc, {"300": ["/usr/bin/python3", "-u", target]})

        kill_calls = []
        killpg_calls = []
        alive = {"300": True}

        def fake_kill(pid, sig):
            kill_calls.append((pid, sig))
            if sig == signal.SIGKILL:
                alive[str(pid)] = False

        def fake_killpg(pgid, sig):
            killpg_calls.append((pgid, sig))

        # Simulate target pgid matching self_pgid
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=301,
            kill_fn=fake_kill,
            killpg_fn=fake_killpg,
            getpgid_fn=lambda pid: 300,
            is_alive_fn=lambda pid, _own_pg: alive[str(pid)],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            grace_timeout=0.05,
            pgroup_term_timeout=0.05,
            poll_interval=0.01,
        )
        self.assertEqual(stopped, [300])
        self.assertEqual(kill_calls, [(300, signal.SIGTERM), (300, signal.SIGKILL)])
        self.assertEqual(killpg_calls, [])


if __name__ == "__main__":
    unittest.main()
