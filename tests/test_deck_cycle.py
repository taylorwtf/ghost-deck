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

    def test_process_group_leader_sends_killpg_sigterm_and_exits_before_sigkill(self):
        target = "/root/deck/lte/lte_watch.py"
        _make_fake_proc(self.proc, {"601": ["/usr/bin/python3", "-u", target]})

        single_kills = []
        pg_kills = []
        alive_checks = [True, False]
        now_t = [0.0]

        def fake_sleep(dt):
            now_t[0] += dt

        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: single_kills.append((pid, sig)),
            killpg_fn=lambda pgid, sig: pg_kills.append((pgid, sig)),
            getpgid_fn=lambda pid: pid,
            grace_timeout=2.0,
            poll_interval=0.05,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: now_t[0],
            pgid_alive_fn=lambda _pgid: alive_checks.pop(0) if alive_checks else False,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [601])
        self.assertEqual(single_kills, [])
        self.assertEqual(pg_kills, [(601, signal.SIGTERM)])
        self.assertIn("STOPPED %s pid=601\n" % target, stdout.getvalue())
        self.assertNotIn("KILLED", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_process_group_leader_escalates_to_sigkill_after_grace_timeout(self):
        target = "/root/deck/talk_ptt.py"
        _make_fake_proc(self.proc, {"701": ["/usr/bin/python3", "-u", target]})

        single_kills = []
        pg_kills = []
        now_t = [0.0]

        def fake_sleep(dt):
            now_t[0] += dt

        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: single_kills.append((pid, sig)),
            killpg_fn=lambda pgid, sig: pg_kills.append((pgid, sig)),
            getpgid_fn=lambda pid: pid,
            grace_timeout=0.25,
            poll_interval=0.05,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: now_t[0],
            pgid_alive_fn=lambda _pgid: True,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [701])
        self.assertEqual(single_kills, [])
        self.assertEqual(pg_kills, [(701, signal.SIGTERM), (701, signal.SIGKILL)])
        self.assertIn("STOPPED %s pid=701\n" % target, stdout.getvalue())
        self.assertIn("KILLED %s pgid=701\n" % target, stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_non_leader_pid_falls_back_to_single_pid_without_signaling_pgid(self):
        target = "/root/deck/lte/lte_watch.py"
        _make_fake_proc(self.proc, {"802": ["/usr/bin/python3", "-u", target]})

        single_kills = []
        pg_kills = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        stopped = deck_cycle.cycle_daemon(
            target,
            proc_root=self.proc,
            self_pid=99999,
            kill_fn=lambda pid, sig: single_kills.append((pid, sig)),
            killpg_fn=lambda pgid, sig: pg_kills.append((pgid, sig)),
            getpgid_fn=lambda pid: 800 if pid == 802 else pid,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(stopped, [802])
        self.assertEqual(single_kills, [(802, signal.SIGTERM)])
        self.assertEqual(pg_kills, [])
        self.assertEqual(stdout.getvalue(), "STOPPED %s pid=802\n" % target)
        self.assertEqual(stderr.getvalue(), "")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc and process groups required")
class TestDeckCycleLinuxIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _wait_file(self, path, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while not os.path.exists(path) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(path), f"Timed out waiting for {path}")

    def _wait_pid_dead(self, pid, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        self.fail(f"Process {pid} still alive after {timeout_s}s")

    def test_cycle_terminates_session_leader_daemon_and_child_within_grace_timeout(self):
        child_pid_file = os.path.join(self.tmpdir.name, "child.pid")
        daemon_script = os.path.join(self.tmpdir.name, "fake_daemon_term.py")
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"with open({child_pid_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write(str(child.pid))\n"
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
            self._wait_file(child_pid_file)
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            self.assertEqual(os.getpgid(proc.pid), proc.pid)
            self.assertEqual(os.getpgid(child_pid), proc.pid)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    grace_timeout=3.0,
                    stdout=stdout,
                    stderr=stderr,
                )
            self.assertEqual(stopped, [proc.pid])
            self.assertNotIn("KILLED", stdout.getvalue())
            self.assertEqual(stderr.getvalue(), "")
            proc.wait(timeout=3)
            self._wait_pid_dead(child_pid)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_cycle_escalates_to_sigkill_when_child_ignores_sigterm(self):
        child_pid_file = os.path.join(self.tmpdir.name, "stubborn_child.pid")
        daemon_script = os.path.join(self.tmpdir.name, "fake_daemon_stubborn.py")
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, signal, subprocess, sys, time\n"
                "child = subprocess.Popen([\n"
                "    sys.executable, '-c',\n"
                "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)',\n"
                "])\n"
                f"with open({child_pid_file!r}, 'w', encoding='utf-8') as f:\n"
                "    f.write(str(child.pid))\n"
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
            self._wait_file(child_pid_file)
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            # Give the child a moment to install SIG_IGN before signaling
            time.sleep(0.15)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    grace_timeout=0.3,
                    poll_interval=0.05,
                    stdout=stdout,
                    stderr=stderr,
                )
            self.assertEqual(stopped, [proc.pid])
            self.assertIn("KILLED %s pgid=%d\n" % (daemon_script, proc.pid), stdout.getvalue())
            self.assertEqual(stderr.getvalue(), "")
            proc.wait(timeout=3)
            self._wait_pid_dead(child_pid)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_cycle_non_leader_daemon_does_not_signal_parent_group(self):
        daemon_pid_file = os.path.join(self.tmpdir.name, "nonleader_daemon.pid")
        sibling_pid_file = os.path.join(self.tmpdir.name, "sibling.pid")
        daemon_script = os.path.join(self.tmpdir.name, "fake_nonleader_daemon.py")
        with open(daemon_script, "w", encoding="utf-8") as fh:
            fh.write("import time\nwhile True:\n    time.sleep(0.1)\n")

        launcher_code = (
            "import subprocess, sys, time\n"
            f"d = subprocess.Popen([sys.executable, '-u', {daemon_script!r}])\n"
            "s = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({daemon_pid_file!r}, 'w').write(str(d.pid))\n"
            f"open({sibling_pid_file!r}, 'w').write(str(s.pid))\n"
            "while True:\n"
            "    time.sleep(0.1)\n"
        )
        shell_sim = subprocess.Popen(
            [sys.executable, "-c", launcher_code],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        daemon_pid = None
        sibling_pid = None
        try:
            self._wait_file(daemon_pid_file)
            self._wait_file(sibling_pid_file)
            with open(daemon_pid_file, "r", encoding="utf-8") as fh:
                daemon_pid = int(fh.read().strip())
            with open(sibling_pid_file, "r", encoding="utf-8") as fh:
                sibling_pid = int(fh.read().strip())

            self.assertNotEqual(os.getpgid(daemon_pid), daemon_pid)
            self.assertEqual(os.getpgid(daemon_pid), shell_sim.pid)
            self.assertEqual(os.getpgid(sibling_pid), shell_sim.pid)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(deck_cycle, "PYTHON_BIN", sys.executable):
                stopped = deck_cycle.cycle_daemon(
                    daemon_script,
                    grace_timeout=1.0,
                    stdout=stdout,
                    stderr=stderr,
                )
            self.assertEqual(stopped, [daemon_pid])
            self.assertEqual(stderr.getvalue(), "")
            # Give OS a moment to process signals
            time.sleep(0.2)
            # Parent "shell" and sibling in the same process group MUST still be alive
            self.assertIsNone(shell_sim.poll())
            os.kill(sibling_pid, 0)
        finally:
            try:
                os.killpg(shell_sim.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            shell_sim.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
