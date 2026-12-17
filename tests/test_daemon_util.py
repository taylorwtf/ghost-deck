import errno
import fcntl
import importlib.util
import json
import os
import py_compile
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import daemon_util  # noqa: E402

SIX_DAEMONS = (
    "gnss_log",
    "modem_log",
    "sensor_daemon",
    "talk_ptt",
    "lte_decode",
    "usb_pull",
)


def _load_deck_module(name):
    path = os.path.join(DECK_DIR, "%s.py" % name)
    spec = importlib.util.spec_from_file_location("test_mod_%s" % name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestAcquireLock(unittest.TestCase):
    def test_concurrent_acquire_lock_preserves_first_pid(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_dir = os.path.join(tmpdir, "run")
            lock_path = os.path.join(lock_dir, "test.lock")
            ready_file = os.path.join(tmpdir, "ready")

            holder_code = (
                "import os, sys, time\n"
                "sys.path.insert(0, %r)\n"
                "import daemon_util\n"
                "fh = daemon_util.acquire_lock('test', lock_dir=%r)\n"
                "open(%r, 'w').write(str(os.getpid()))\n"
                "time.sleep(10)\n"
            ) % (DECK_DIR, lock_dir, ready_file)

            contender_code = (
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "import daemon_util\n"
                "daemon_util.acquire_lock('test', lock_dir=%r)\n"
                "sys.exit(99)\n"
            ) % (DECK_DIR, lock_dir)

            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.time() + 5.0
                while not os.path.exists(ready_file) and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(ready_file), "holder did not acquire lock")

                # Check directory and file permissions
                dir_mode = stat.S_IMODE(os.stat(lock_dir).st_mode)
                file_mode = stat.S_IMODE(os.stat(lock_path).st_mode)
                self.assertEqual(dir_mode, 0o700)
                self.assertEqual(file_mode, 0o600)

                contender = subprocess.run(
                    [sys.executable, "-c", contender_code],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(contender.returncode, 0, contender.stderr)

                with open(lock_path, "r") as fh:
                    recorded_pid = fh.read().strip()
                self.assertEqual(recorded_pid, str(holder.pid))
            finally:
                holder.terminate()
                holder.wait(timeout=5)
                if holder.stdout:
                    holder.stdout.close()
                if holder.stderr:
                    holder.stderr.close()

    def test_symlink_lockfile_rejected_by_o_nofollow(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_dir = os.path.join(tmpdir, "run")
            os.makedirs(lock_dir, mode=0o700)
            target = os.path.join(tmpdir, "victim.txt")
            with open(target, "w") as fh:
                fh.write("do-not-truncate")
            symlink_lock = os.path.join(lock_dir, "symtest.lock")
            os.symlink(target, symlink_lock)

            with self.assertRaises(OSError) as ctx:
                daemon_util.acquire_lock("symtest", lock_dir=lock_dir)
            self.assertEqual(ctx.exception.errno, errno.ELOOP)

            with open(target, "r") as fh:
                self.assertEqual(fh.read(), "do-not-truncate")


class TestAtomicWriteJson(unittest.TestCase):
    def test_atomic_write_json_calls_fsync_and_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "state.json")
            payload = {"status": "ok", "count": 42, "nested": [1, 2, 3]}

            with mock.patch("daemon_util.os.fsync", wraps=os.fsync) as mock_fsync:
                daemon_util.atomic_write_json(dest, payload)
                self.assertEqual(mock_fsync.call_count, 1)

            with open(dest, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), payload)

            leftovers = [f for f in os.listdir(tmpdir) if f.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_atomic_write_json_cleans_up_tmp_on_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "state.json")
            daemon_util.atomic_write_json(dest, {"initial": True})

            with self.assertRaises(TypeError):
                daemon_util.atomic_write_json(dest, {"bad": object()})

            # Original file remains intact and valid
            with open(dest, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"initial": True})

            leftovers = [f for f in os.listdir(tmpdir) if f.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_atomic_write_json_valid_under_concurrent_readers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "concurrent.json")
            daemon_util.atomic_write_json(dest, {"seq": 0, "pad": "x" * 2048})
            stop_ev = threading.Event()
            errors = []

            def reader():
                while not stop_ev.is_set():
                    try:
                        with open(dest, "r", encoding="utf-8") as fh:
                            obj = json.load(fh)
                        if "seq" not in obj:
                            errors.append("missing seq")
                    except Exception as exc:
                        errors.append(repr(exc))

            t = threading.Thread(target=reader)
            t.start()
            try:
                for i in range(1, 50):
                    daemon_util.atomic_write_json(dest, {"seq": i, "pad": "y" * 2048})
            finally:
                stop_ev.set()
                t.join(timeout=5)

            self.assertEqual(errors, [])


class TestShutdownHandler(unittest.TestCase):
    def test_install_shutdown_handler_sigterm(self):
        orig_term = signal.getsignal(signal.SIGTERM)
        orig_int = signal.getsignal(signal.SIGINT)
        called = []
        try:
            should_stop = daemon_util.install_shutdown_handler(
                on_shutdown=lambda: called.append("stopped")
            )
            self.assertFalse(should_stop())
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertTrue(should_stop())
            self.assertEqual(called, ["stopped"])
            # Second signal does not double-invoke callback
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertEqual(called, ["stopped"])
        finally:
            signal.signal(signal.SIGTERM, orig_term)
            signal.signal(signal.SIGINT, orig_int)


class TestSensorDaemon(unittest.TestCase):
    def test_read_ev_on_idle_nonblocking_pipe_returns_none(self):
        sensor_daemon = _load_deck_module("sensor_daemon")
        r_fd, w_fd = os.pipe()
        try:
            flags = fcntl.fcntl(r_fd, fcntl.F_GETFL)
            fcntl.fcntl(r_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            with os.fdopen(r_fd, "rb", buffering=0) as rf:
                r_fd = None
                # Idle pipe returns None from raw read(24); must not raise TypeError
                self.assertIsNone(sensor_daemon.read_ev(rf))

                # Short read (< 24 bytes) returns None
                os.write(w_fd, b"\x00" * 8)
                self.assertIsNone(sensor_daemon.read_ev(rf))

                # Valid 24-byte input_event decodes properly
                pkt = struct.pack("<qqHHi", 1234, 5678, 3, 1, -42)
                os.write(w_fd, pkt)
                self.assertEqual(sensor_daemon.read_ev(rf), (3, 1, -42))
        finally:
            if r_fd is not None:
                os.close(r_fd)
            os.close(w_fd)


class TestTalkPtt(unittest.TestCase):
    def _write_fake_tinycap(self, path, ignore_sigint=False):
        with open(path, "w") as fh:
            fh.write("#!/usr/bin/env python3\n")
            fh.write("import signal, sys, time\n")
            fh.write("wav = sys.argv[1]\n")
            fh.write("open(wav, 'wb').write(b'RIFFTEST')\n")
            if ignore_sigint:
                fh.write("signal.signal(signal.SIGINT, signal.SIG_IGN)\n")
            fh.write("time.sleep(30)\n")
        os.chmod(path, 0o755)

    def test_stop_rec_reaps_killed_child_without_zombie(self):
        talk_ptt = _load_deck_module("talk_ptt")
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_cap = os.path.join(tmpdir, "fake_tinycap.py")
            self._write_fake_tinycap(fake_cap, ignore_sigint=True)

            talk_ptt.TINYCAP = fake_cap
            talk_ptt.TALK_DIR = os.path.join(tmpdir, "talk")
            talk_ptt.TALK_JSONL = os.path.join(tmpdir, "talk.jsonl")
            talk_ptt.ALERTS = os.path.join(tmpdir, "alerts.jsonl")
            os.makedirs(talk_ptt.TALK_DIR, exist_ok=True)

            talk_ptt.start_rec(time.time())
            child = talk_ptt.rec_proc
            self.assertIsNotNone(child)
            time.sleep(0.1)

            # Force wait(timeout=5) to timeout quickly so kill()+wait(timeout=2) is exercised
            orig_wait = child.wait
            calls = []

            def fast_wait(timeout=None):
                calls.append(timeout)
                if len(calls) == 1:
                    raise subprocess.TimeoutExpired(child.args, timeout)
                return orig_wait(timeout=timeout)

            child.wait = fast_wait
            talk_ptt.stop_rec(time.time(), "test-kill")

            self.assertEqual(calls, [5, 2])
            self.assertIsNotNone(child.returncode)
            self.assertFalse(talk_ptt.active)
            self.assertIsNone(talk_ptt.rec_proc)

    def test_talk_ptt_max_dur_and_sigterm_clean_exit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_cap = os.path.join(tmpdir, "fake_tinycap.py")
            self._write_fake_tinycap(fake_cap, ignore_sigint=False)
            lock_dir = os.path.join(tmpdir, "run")
            talk_dir = os.path.join(tmpdir, "talk")
            talk_jsonl = os.path.join(tmpdir, "talk.jsonl")
            alerts_jsonl = os.path.join(tmpdir, "alerts.jsonl")
            fifo_path = os.path.join(tmpdir, "event1.fifo")
            os.mkfifo(fifo_path)

            # Subprocess runs talk_ptt.main() with redirected paths, short MAX_DUR=0.3s,
            # and event1 pointing to our FIFO.
            runner = (
                "import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import daemon_util, talk_ptt\n"
                "_orig_lock = daemon_util.acquire_lock\n"
                "daemon_util.acquire_lock = lambda name, lock_dir=%r: _orig_lock(name, lock_dir=%r)\n"
                "talk_ptt.TINYCAP = %r\n"
                "talk_ptt.TALK_DIR = %r\n"
                "talk_ptt.TALK_JSONL = %r\n"
                "talk_ptt.ALERTS = %r\n"
                "talk_ptt.MAX_DUR = 0.3\n"
                "_orig_open = talk_ptt.open_node\n"
                "def _open(p):\n"
                "    if p == '/dev/input/event1':\n"
                "        return _orig_open(%r)\n"
                "    raise OSError('no device')\n"
                "talk_ptt.open_node = _open\n"
                "talk_ptt.main()\n"
            ) % (
                DECK_DIR,
                lock_dir,
                lock_dir,
                fake_cap,
                talk_dir,
                talk_jsonl,
                alerts_jsonl,
                fifo_path,
            )

            # Open FIFO writer side with O_RDWR so open_node(O_RDONLY|O_NONBLOCK) succeeds
            fifo_w = os.open(fifo_path, os.O_RDWR | os.O_NONBLOCK)
            proc = subprocess.Popen(
                [sys.executable, "-c", runner],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Wait for init line
                deadline = time.time() + 5.0
                while not os.path.exists(talk_jsonl) and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(talk_jsonl))

                # Trigger touch-down (ABS_MT_TRACKING_ID = 57, val = 1) -> starts tinycap
                ev_down = struct.pack("<qqHHi", 0, 0, 3, 57, 1)
                os.write(fifo_w, ev_down)

                # Wait for MAX_DUR (0.3s) to stop the first recording automatically
                deadline = time.time() + 5.0
                rows = []
                while time.time() < deadline:
                    with open(talk_jsonl, "r") as fh:
                        rows = [json.loads(line) for line in fh if line.strip()]
                    if any(r.get("why") == "max-dur" for r in rows):
                        break
                    time.sleep(0.05)
                self.assertTrue(
                    any(r.get("why") == "max-dur" for r in rows),
                    "expected max-dur stop in %r" % (rows,),
                )

                # Lift finger then press again so a second recording is active when SIGTERM arrives
                ev_up = struct.pack("<qqHHi", 0, 0, 3, 57, -1)
                os.write(fifo_w, ev_up)
                time.sleep(0.1)
                os.write(fifo_w, ev_down)
                time.sleep(0.15)

                # Send SIGTERM -> should stop tinycap, log shutdown, and exit 0
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, err)

                with open(talk_jsonl, "r") as fh:
                    rows = [json.loads(line) for line in fh if line.strip()]
                self.assertTrue(
                    any(r.get("why") == "shutdown" for r in rows),
                    "expected shutdown stop in %r" % (rows,),
                )
                with open(alerts_jsonl, "r") as fh:
                    alert_rows = [json.loads(line) for line in fh if line.strip()]
                self.assertGreaterEqual(len(alert_rows), 2)
            finally:
                os.close(fifo_w)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


class TestAllSixDaemons(unittest.TestCase):
    def test_syntax_and_clean_import_for_all_daemons(self):
        py_compile.compile(os.path.join(DECK_DIR, "daemon_util.py"), doraise=True)
        for name in SIX_DAEMONS:
            path = os.path.join(DECK_DIR, "%s.py" % name)
            py_compile.compile(path, doraise=True)
            # Verify each daemon imports daemon_util cleanly from an arbitrary cwd
            res = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import importlib.util\n"
                        "spec = importlib.util.spec_from_file_location(%r, %r)\n"
                        "mod = importlib.util.module_from_spec(spec)\n"
                        "spec.loader.exec_module(mod)\n"
                        "assert hasattr(mod, 'daemon_util')\n"
                    )
                    % (name, path),
                ],
                cwd="/tmp",
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                res.returncode,
                0,
                "Failed to import %s: stdout=%s stderr=%s" % (name, res.stdout, res.stderr),
            )

    def test_duplicate_launch_exits_zero_for_all_six_daemons(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_dir = os.path.join(tmpdir, "run")
            for name in SIX_DAEMONS:
                # Hold the lock in this process
                fh = daemon_util.acquire_lock(name, lock_dir=lock_dir)
                try:
                    lock_path = os.path.join(lock_dir, "%s.lock" % name)
                    # Launch a subprocess that invokes the daemon's entry point with
                    # daemon_util.acquire_lock redirected to tmpdir/run
                    if name == "lte_decode":
                        entry = "runpy.run_path(%r, run_name='__main__')" % os.path.join(
                            DECK_DIR, "%s.py" % name
                        )
                    else:
                        entry = (
                            "spec = importlib.util.spec_from_file_location(%r, %r)\n"
                            "mod = importlib.util.module_from_spec(spec)\n"
                            "spec.loader.exec_module(mod)\n"
                            "mod.main()\n"
                        ) % (name, os.path.join(DECK_DIR, "%s.py" % name))

                    code = (
                        "import importlib.util, runpy, sys\n"
                        "sys.path.insert(0, %r)\n"
                        "import daemon_util\n"
                        "_orig = daemon_util.acquire_lock\n"
                        "daemon_util.acquire_lock = lambda n, lock_dir=%r: _orig(n, lock_dir=%r)\n"
                        "%s\n"
                    ) % (DECK_DIR, lock_dir, lock_dir, entry)

                    res = subprocess.run(
                        [sys.executable, "-c", code],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(
                        res.returncode,
                        0,
                        "Duplicate %s did not exit 0: stderr=%s" % (name, res.stderr),
                    )
                    with open(lock_path, "r") as lf:
                        self.assertEqual(
                            lf.read().strip(),
                            str(os.getpid()),
                            "Duplicate %s corrupted lockfile PID" % name,
                        )
                finally:
                    fh.close()


if __name__ == "__main__":
    unittest.main()
