import os
import select
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LTE_DIR = os.path.join(REPO_ROOT, "deck", "lte")
if LTE_DIR not in sys.path:
    sys.path.insert(0, LTE_DIR)

import lte_watch


class TestLteWatchBlocking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_watch_blocking_")
        self.sock_path = os.path.join(self.tmpdir, "run", "diag.sock")
        self.dev_sock, self.bridge_sock = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM
        )

    def tearDown(self):
        for s in (self.dev_sock, self.bridge_sock):
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_serve_diag_blocks_idle_without_polling_and_stops_promptly(self):
        st = {}
        stop_event = threading.Event()
        ready_event = threading.Event()
        exit_event = threading.Event()

        select_calls = []
        real_select = select.select

        def _spy_select(rlist, wlist, xlist, *args):
            timeout = args[0] if args else None
            select_calls.append(timeout)
            return real_select(rlist, wlist, xlist, *args)

        with mock.patch.object(lte_watch.select, "select", side_effect=_spy_select):
            t = threading.Thread(
                target=lte_watch.serve_diag,
                kwargs={
                    "fd": self.bridge_sock.fileno(),
                    "st": st,
                    "sock_path": self.sock_path,
                    "allowed_uid": os.geteuid(),
                    "tap_port": 0,
                    "stop_event": stop_event,
                    "ready_event": ready_event,
                    "exit_event": exit_event,
                },
                daemon=True,
            )
            t.start()
            self.assertTrue(ready_event.wait(timeout=2.0))
            # Idle for 0.6s: accept loops must block with timeout=None (no 0.2s polling)
            time.sleep(0.6)
            idle_calls = list(select_calls)
            # Only 2 initial select calls (ctrl_accept + tap_accept), zero 0.2s timeouts
            self.assertLessEqual(len(idle_calls), 3)
            for to in idle_calls:
                self.assertIsNone(to)

            t0 = time.monotonic()
            stop_event.set()
            self.assertTrue(exit_event.wait(timeout=1.0))
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive())
            self.assertLess(time.monotonic() - t0, 0.5)

    def test_run_capture_window_rotates_at_timeout_without_polling(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
        stop_event = threading.Event()
        t0 = time.monotonic()
        rotated = lte_watch._run_capture_window(
            cmd, timeout_s=0.15, cwd=self.tmpdir, stop_event=stop_event
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(rotated)
        self.assertGreaterEqual(elapsed, 0.12)
        self.assertLess(elapsed, 1.5)

    def test_run_capture_window_wakes_immediately_on_stop_event(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
        stop_event = threading.Event()

        def _trigger_stop():
            time.sleep(0.1)
            stop_event.set()

        threading.Thread(target=_trigger_stop, daemon=True).start()
        t0 = time.monotonic()
        rotated = lte_watch._run_capture_window(
            cmd, timeout_s=600, cwd=self.tmpdir, stop_event=stop_event
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(rotated)
        self.assertLess(elapsed, 1.0)

    def test_run_capture_window_returns_immediately_on_early_proc_exit(self):
        cmd = [sys.executable, "-c", "pass"]
        stop_event = threading.Event()
        t0 = time.monotonic()
        rotated = lte_watch._run_capture_window(
            cmd, timeout_s=600, cwd=self.tmpdir, stop_event=stop_event
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(rotated)
        self.assertLess(elapsed, 1.0)

    def test_tap_subscriber_writer_unblocks_on_close_without_polling(self):
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            closed_event = threading.Event()
            sub = lte_watch._TapSubscriber(
                s1,
                maxlen=4,
                on_close=lambda _: closed_event.set(),
                on_write_reject=lambda: None,
            )
            sub.start()
            time.sleep(0.05)
            t0 = time.monotonic()
            sub.close()
            self.assertTrue(closed_event.wait(timeout=1.0))
            self.assertLess(time.monotonic() - t0, 0.2)
        finally:
            s1.close()
            s2.close()


if __name__ == "__main__":
    unittest.main()
