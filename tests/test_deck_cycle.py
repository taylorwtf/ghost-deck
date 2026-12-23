import io
import os
import signal
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
