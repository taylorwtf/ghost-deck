import fcntl
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pdeathsig  # noqa: E402
import talk_ptt  # noqa: E402


def _write_executable(path, content):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _wait_for_file(path, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    while not os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.02)
    return os.path.exists(path)


def _wait_for_pid_exit(pid, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    return False


class TestPdeathsigUnit(unittest.TestCase):
    def test_set_pdeathsig_noop_on_non_linux(self):
        result = pdeathsig.set_pdeathsig(signal.SIGTERM, expected_ppid=1234, platform="darwin")
        self.assertFalse(result)

    def test_set_pdeathsig_invokes_prctl_and_checks_ppid(self):
        calls = []

        def fake_prctl(opt, sig, a3, a4, a5):
            calls.append((opt, sig, a3, a4, a5))
            return 0

        ok = pdeathsig.set_pdeathsig(
            signal.SIGTERM,
            expected_ppid=4242,
            prctl_fn=fake_prctl,
            getppid_fn=lambda: 4242,
            platform="linux",
        )
        self.assertTrue(ok)
        self.assertEqual(calls, [(pdeathsig.PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)])

    def test_set_pdeathsig_raises_parent_exited_on_ppid_mismatch(self):
        calls = []

        def fake_prctl(opt, sig, a3, a4, a5):
            calls.append((opt, sig))
            return 0

        with self.assertRaises(pdeathsig.ParentExitedError):
            pdeathsig.set_pdeathsig(
                signal.SIGINT,
                expected_ppid=4242,
                prctl_fn=fake_prctl,
                getppid_fn=lambda: 1,
                platform="linux",
            )
        self.assertEqual(calls, [(pdeathsig.PR_SET_PDEATHSIG, int(signal.SIGINT))])

    def test_cli_main_aborts_without_exec_when_parent_already_exited(self):
        exec_calls = []
        rc = pdeathsig.main(
            ["--sig", str(int(signal.SIGTERM)), "--ppid", "99999", "--", "/bin/true"],
            prctl_fn=lambda *_args: 0,
            getppid_fn=lambda: 1,
            execvp_fn=lambda exe, argv: exec_calls.append((exe, argv)),
            platform="linux",
        )
        self.assertEqual(rc, 128 + int(signal.SIGTERM))
        self.assertEqual(exec_calls, [])

    def test_cli_main_execs_target_when_parent_matches(self):
        exec_calls = []
        rc = pdeathsig.main(
            ["--sig", str(int(signal.SIGTERM)), "--ppid", "777", "--", "/bin/echo", "ok"],
            prctl_fn=lambda *_args: 0,
            getppid_fn=lambda: 777,
            execvp_fn=lambda exe, argv: exec_calls.append((exe, argv)),
            platform="linux",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(exec_calls, [("/bin/echo", ["/bin/echo", "ok"])])

    def test_wrap_command_non_linux_returns_original_command(self):
        cmd = [sys.executable, "-c", "pass"]
        wrapped = pdeathsig.wrap_command(cmd, signal.SIGTERM, platform="darwin")
        self.assertEqual(wrapped, cmd)

    def test_wrap_command_missing_executable_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            pdeathsig.wrap_command(["/nonexistent/path/to/binary"], signal.SIGTERM, platform="linux")

    def test_make_preexec_returns_none_on_non_linux(self):
        self.assertIsNone(pdeathsig.make_preexec(signal.SIGINT, platform="darwin"))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux PR_SET_PDEATHSIG required")
class TestLinuxParentDeathEnforcement(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_pdeathsig_test_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def test_lte_watch_sigkill_delivers_sigterm_to_qcsuper_child_without_orphan(self):
        child_pid_file = os.path.join(self.tmpdir, "qcsuper.pid")
        child_sig_file = os.path.join(self.tmpdir, "qcsuper.sig")

        stub_qcsuper = _write_executable(
            os.path.join(self.tmpdir, "stub_qcsuper.py"),
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time\n"
            "running = True\n"
            "def on_term(signum, _frame):\n"
            "    global running\n"
            f"    with open({child_sig_file!r}, 'w', encoding='utf-8') as fh:\n"
            "        fh.write('SIGTERM')\n"
            "    running = False\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            f"with open({child_pid_file!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
            "sys.exit(0)\n",
        )

        # Spawn a multithreaded lte_watch runner to exercise fork-safe wrapper spawn.
        runner_code = (
            "import sys, threading, time\n"
            f"sys.path.insert(0, {LTE_DIR!r})\n"
            "import lte_watch\n"
            "stop = threading.Event()\n"
            "def bg():\n"
            "    while not stop.is_set():\n"
            "        time.sleep(0.02)\n"
            "for _ in range(3):\n"
            "    threading.Thread(target=bg, daemon=True).start()\n"
            f"lte_watch._run_capture_window([sys.executable, {stub_qcsuper!r}], 30.0, cwd={self.tmpdir!r})\n"
        )

        parent = subprocess.Popen(
            [sys.executable, "-u", "-c", runner_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        child_pid = None
        try:
            self.assertTrue(_wait_for_file(child_pid_file, timeout_s=5.0), "stub qcsuper did not start")
            with open(child_pid_file, "r", encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())

            # Hard-kill parent daemon (simulating OOM kill or SIGKILL)
            os.kill(parent.pid, signal.SIGKILL)
            parent.wait(timeout=5)

            # Kernel must deliver SIGTERM to stub_qcsuper and terminate it promptly
            self.assertTrue(
                _wait_for_pid_exit(child_pid, timeout_s=5.0),
                f"orphaned qcsuper child pid={child_pid} survived parent SIGKILL",
            )
            self.assertTrue(_wait_for_file(child_sig_file, timeout_s=2.0))
            with open(child_sig_file, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "SIGTERM")
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_talk_ptt_sigkill_delivers_sigint_to_tinycap_and_releases_alsa_lock(self):
        lock_path = os.path.join(self.tmpdir, "talk_ptt.lock")
        alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_dir = os.path.join(self.tmpdir, "talk_sigkill")
        talk_jsonl = os.path.join(self.tmpdir, "talk_sigkill.jsonl")
        alerts_jsonl = os.path.join(self.tmpdir, "alerts_sigkill.jsonl")
        tinycap_pid_file = os.path.join(self.tmpdir, "tinycap.pid")
        tinycap_sig_file = os.path.join(self.tmpdir, "tinycap.sig")
        fifo_path = os.path.join(self.tmpdir, "event1.fifo")
        os.mkfifo(fifo_path)

        stub_tinycap = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap_sigkill.py"),
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time\n"
            "running = True\n"
            "def on_int(signum, _frame):\n"
            "    global running\n"
            f"    with open({tinycap_sig_file!r}, 'w', encoding='utf-8') as fh:\n"
            "        fh.write('SIGINT')\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            f"with open({tinycap_pid_file!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
            "sys.exit(0)\n",
        )

        runner_code = (
            "import os, sys\n"
            f"sys.path.insert(0, {DECK_DIR!r})\n"
            "import talk_ptt\n"
            f"talk_ptt.LOCK = {lock_path!r}\n"
            f"talk_ptt.ALSA_LOCK = {alsa_lock!r}\n"
            f"talk_ptt.TALK_DIR = {talk_dir!r}\n"
            f"talk_ptt.TALK_JSONL = {talk_jsonl!r}\n"
            f"talk_ptt.ALERTS = {alerts_jsonl!r}\n"
            f"talk_ptt.TINYCAP = {stub_tinycap!r}\n"
            "_orig_open_node = talk_ptt.open_node\n"
            "def _patched_open_node(path):\n"
            "    if path == '/dev/input/event1':\n"
            f"        return _orig_open_node({fifo_path!r})\n"
            "    raise OSError('disabled in test')\n"
            "talk_ptt.open_node = _patched_open_node\n"
            "talk_ptt.main()\n"
        )

        parent = subprocess.Popen(
            [sys.executable, "-u", "-c", runner_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        fifo_w = None
        tinycap_pid = None
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    wfd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
                    fifo_w = os.fdopen(wfd, "wb", buffering=0)
                    break
                except OSError:
                    time.sleep(0.02)
            self.assertIsNotNone(fifo_w, "talk_ptt did not open test FIFO")

            # Trigger recording start
            fifo_w.write(talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, 1))
            self.assertTrue(_wait_for_file(tinycap_pid_file, timeout_s=5.0), "stub tinycap did not start")

            with open(tinycap_pid_file, "r", encoding="utf-8") as fh:
                tinycap_pid = int(fh.read().strip())

            # Hard-kill talk_ptt while recording is active
            os.kill(parent.pid, signal.SIGKILL)
            parent.wait(timeout=5)

            # Kernel must deliver SIGINT to tinycap and terminate it promptly
            self.assertTrue(
                _wait_for_pid_exit(tinycap_pid, timeout_s=5.0),
                f"orphaned tinycap child pid={tinycap_pid} survived parent SIGKILL",
            )
            self.assertTrue(_wait_for_file(tinycap_sig_file, timeout_s=2.0))
            with open(tinycap_sig_file, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "SIGINT")

            # ALSA lockfile must be released when talk_ptt dies
            with open(alsa_lock, "r+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            if fifo_w is not None:
                try:
                    fifo_w.close()
                except OSError:
                    pass
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            if tinycap_pid is not None:
                try:
                    os.kill(tinycap_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
