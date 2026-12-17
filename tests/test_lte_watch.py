#!/usr/bin/env python3
"""Unit tests for hardened DIAG bridge, flock contention, signal cleanup, state locking, and ring trimming in lte_watch.py."""

import errno
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LTE_DIR = os.path.join(REPO_ROOT, "deck", "lte")
sys.path.insert(0, LTE_DIR)

import lte_watch  # noqa: E402


class TestLteWatchHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_watch_test_")
        self.orig = {
            "DIAG": lte_watch.DIAG,
            "RING": lte_watch.RING,
            "STATE": lte_watch.STATE,
            "SIDE": lte_watch.SIDE,
            "QCS": lte_watch.QCS,
            "CAP_BYTES": lte_watch.CAP_BYTES,
            "ROTATE_S": lte_watch.ROTATE_S,
            "PORT": lte_watch.PORT,
            "POLL_TIMEOUT_S": lte_watch.POLL_TIMEOUT_S,
            "OPEN_ATTEMPTS": lte_watch.OPEN_ATTEMPTS,
            "OPEN_RETRY_S": lte_watch.OPEN_RETRY_S,
            "CAPTURE_POLL_S": lte_watch.CAPTURE_POLL_S,
            "TRIM_INTERVAL_S": lte_watch.TRIM_INTERVAL_S,
            "TERM_GRACE_S": lte_watch.TERM_GRACE_S,
            "MIN_RUN_S": lte_watch.MIN_RUN_S,
            "BACKOFF_S": lte_watch.BACKOFF_S,
            "STATE_INTERVAL_S": lte_watch.STATE_INTERVAL_S,
        }
        lte_watch.RING = os.path.join(self.tmpdir, "ring")
        lte_watch.STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_watch.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        lte_watch.QCS = os.path.join(self.tmpdir, "qcsuper")
        os.makedirs(lte_watch.RING, exist_ok=True)
        os.makedirs(lte_watch.QCS, exist_ok=True)
        lte_watch._shutdown_event.clear()

    def tearDown(self):
        lte_watch._shutdown_event.clear()
        for k, v in self.orig.items():
            setattr(lte_watch, k, v)
        for root, dirs, files in os.walk(self.tmpdir, topdown=False):
            for name in files:
                try:
                    os.unlink(os.path.join(root, name))
                except OSError:
                    pass
            for name in dirs:
                try:
                    os.rmdir(os.path.join(root, name))
                except OSError:
                    pass
        try:
            os.rmdir(self.tmpdir)
        except OSError:
            pass

    def test_pump_survives_idle_nonblock_and_eagain(self):
        """pump() must poll O_NONBLOCK fd with select() and retry on EAGAIN without dropping the TCP bridge."""
        lte_watch.POLL_TIMEOUT_S = 0.05
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        s_bridge, s_client = socket.socketpair()
        s_client.settimeout(2.0)
        st = {"bytes": 0}
        lock = threading.Lock()
        stop_ev = threading.Event()

        real_read = os.read
        injected = {"count": 0}

        def flaky_read(fd, n):
            if fd == r_fd and injected["count"] < 2:
                injected["count"] += 1
                if injected["count"] == 1:
                    raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")
                raise OSError(errno.EWOULDBLOCK, "would block")
            return real_read(fd, n)

        try:
            with mock.patch("lte_watch.os.read", side_effect=flaky_read):
                t = threading.Thread(
                    target=lte_watch.pump,
                    args=(r_fd, s_bridge, st, lock, stop_ev),
                    daemon=True,
                )
                t.start()
                # Let pump() sit idle across multiple select() timeouts
                time.sleep(0.18)
                self.assertTrue(t.is_alive(), "pump() exited prematurely on idle O_NONBLOCK fd")

                payload = b"DIAG_FRAME_PAYLOAD_12345"
                os.write(w_fd, payload)
                received = s_client.recv(1024)
                self.assertEqual(received, payload)
                with lock:
                    self.assertEqual(st["bytes"], len(payload))
                self.assertEqual(injected["count"], 2)

                stop_ev.set()
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())
        finally:
            stop_ev.set()
            os.close(r_fd)
            os.close(w_fd)
            s_bridge.close()
            s_client.close()

    def test_pump2_retries_eagain_and_completes_partial_writes(self):
        """pump2() must poll sock/fd, retry EAGAIN, and loop until all bytes are written."""
        lte_watch.POLL_TIMEOUT_S = 0.05
        r_fd, w_fd = os.pipe()
        os.set_blocking(w_fd, False)
        s_bridge, s_client = socket.socketpair()
        st = {}
        lock = threading.Lock()
        stop_ev = threading.Event()

        real_write = os.write
        state = {"eagain": 0}

        def partial_flaky_write(fd, buf):
            if fd == w_fd:
                if state["eagain"] < 2:
                    state["eagain"] += 1
                    raise BlockingIOError(errno.EAGAIN, "write would block")
                chunk = bytes(buf[:4])
                return real_write(fd, chunk)
            return real_write(fd, buf)

        try:
            with mock.patch("lte_watch.os.write", side_effect=partial_flaky_write):
                t = threading.Thread(
                    target=lte_watch.pump2,
                    args=(s_bridge, w_fd, st, lock, stop_ev),
                    daemon=True,
                )
                t.start()
                payload = b"ABCDEFGHIJKLMNOPQRSTUVWX"
                s_client.sendall(payload)
                s_client.shutdown(socket.SHUT_WR)
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())

                written = os.read(r_fd, 1024)
                self.assertEqual(written, payload)
                self.assertEqual(state["eagain"], 2)
        finally:
            stop_ev.set()
            os.close(r_fd)
            os.close(w_fd)
            s_bridge.close()
            s_client.close()

    def test_open_diag_fails_closed_on_flock_contention_and_retries(self):
        """open_diag() must close fd, log lock error, and retry on flock contention."""
        diag_path = os.path.join(self.tmpdir, "fake_diag")
        with open(diag_path, "wb") as f:
            f.write(b"\x00")
        lte_watch.DIAG = diag_path
        lte_watch.OPEN_ATTEMPTS = 3
        lte_watch.OPEN_RETRY_S = 0.02

        holder_fd = os.open(diag_path, os.O_RDWR)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        logs = []
        try:
            with mock.patch("lte_watch._evict_hq_ftm"), \
                 mock.patch("lte_watch.log", side_effect=lambda *a: logs.append(" ".join(map(str, a)))):
                fd = lte_watch.open_diag(stop_event=threading.Event())
                self.assertIsNone(fd, "open_diag() must fail closed when flock is contended")
                lock_logs = [m for m in logs if "lock diag fail" in m]
                self.assertEqual(len(lock_logs), 3)

            # Now test retry succeeding once holder releases flock
            lte_watch.OPEN_ATTEMPTS = 20
            lte_watch.OPEN_RETRY_S = 0.03

            def release_soon():
                time.sleep(0.08)
                fcntl.flock(holder_fd, fcntl.LOCK_UN)

            rel_t = threading.Thread(target=release_soon, daemon=True)
            rel_t.start()
            with mock.patch("lte_watch._evict_hq_ftm"), \
                 mock.patch("lte_watch.log", side_effect=lambda *a: logs.append(" ".join(map(str, a)))):
                fd = lte_watch.open_diag(stop_event=threading.Event())
            rel_t.join(timeout=1.0)
            self.assertIsNotNone(fd, "open_diag() should succeed after lock release")
            try:
                # Verify fd actually holds exclusive flock
                probe_fd = os.open(diag_path, os.O_RDWR)
                try:
                    with self.assertRaises(OSError):
                        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe_fd)
            finally:
                os.close(fd)
        finally:
            os.close(holder_fd)

    def test_serve_diag_readiness_signaling_client_serialization_and_bind_error(self):
        """serve_diag() signals readiness after bind/listen, serializes clients, and reports bind errors."""
        lte_watch.POLL_TIMEOUT_S = 0.05
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        st = {"bytes": 0}
        lock = threading.Lock()
        ready = threading.Event()
        err_slot = {}
        stop_ev = threading.Event()

        srv_t = threading.Thread(
            target=lte_watch.serve_diag,
            args=(r_fd, st, lock, ready, err_slot, stop_ev, 0),
            daemon=True,
        )
        srv_t.start()
        try:
            self.assertTrue(ready.wait(timeout=2.0), "ready_event not set after bind/listen")
            self.assertNotIn("error", err_slot)
            bound_port = err_slot["port"]

            # Client 1 connects, receives DIAG data, disconnects cleanly
            with socket.create_connection(("127.0.0.1", bound_port), timeout=2.0) as c1:
                c1.settimeout(2.0)
                os.write(w_fd, b"FRAME1")
                self.assertEqual(c1.recv(64), b"FRAME1")

            # Client 2 connects after client 1; wait until bridge accepts client 2 before writing FRAME2
            with socket.create_connection(("127.0.0.1", bound_port), timeout=2.0) as c2:
                c2.settimeout(2.0)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    with lock:
                        if st.get("bridge_clients", 0) >= 2:
                            break
                    time.sleep(0.01)
                with lock:
                    self.assertEqual(st.get("bridge_clients"), 2)
                os.write(w_fd, b"FRAME2")
                self.assertEqual(c2.recv(64), b"FRAME2")

            # Test bind failure on already-occupied port
            ready2 = threading.Event()
            err2 = []
            t_fail = threading.Thread(
                target=lte_watch.serve_diag,
                args=(r_fd, st, lock, ready2, err2, stop_ev, bound_port),
                daemon=True,
            )
            t_fail.start()
            self.assertTrue(ready2.wait(timeout=2.0), "ready_event must still fire on bind failure")
            t_fail.join(timeout=2.0)
            self.assertEqual(len(err2), 1)
            self.assertIsInstance(err2[0], OSError)

            stop_ev.set()
            srv_t.join(timeout=2.0)
            self.assertFalse(srv_t.is_alive())
            with lock:
                self.assertEqual(st["bridge_clients"], 2)
                self.assertEqual(st["bytes"], 12)
        finally:
            stop_ev.set()
            srv_t.join(timeout=2.0)
            os.close(r_fd)
            os.close(w_fd)

    def test_main_fails_when_bridge_bind_fails(self):
        """main() must exit non-zero and record BRIDGE_UNAVAILABLE if serve_diag() cannot bind."""
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        lte_watch.PORT = busy_port
        lte_watch.BRIDGE_READY_TIMEOUT_S = 2.0

        r_fd, w_fd = os.pipe()
        try:
            with mock.patch("lte_watch.install_signal_handlers"), \
                 mock.patch("lte_watch.open_diag", return_value=r_fd):
                with self.assertRaises(SystemExit) as cm:
                    lte_watch.main()
            self.assertEqual(cm.exception.code, 1)
            with open(lte_watch.STATE) as f:
                saved = json.load(f)
            self.assertEqual(saved["status"], "BRIDGE_UNAVAILABLE")
            self.assertIn("bridge_error", saved)
        finally:
            blocker.close()
            try:
                os.close(w_fd)
            except OSError:
                pass
            try:
                os.close(r_fd)
            except OSError:
                pass

    def test_terminate_child_sigterm_and_sigkill_fallback(self):
        """terminate_child() terminates responsive children via SIGTERM and falls back to SIGKILL if ignored."""
        # 1. Responsive child exits on SIGTERM
        p1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        lte_watch.terminate_child(p1, grace_s=2.0)
        self.assertIsNotNone(p1.poll())

        # 2. Stubborn child ignoring SIGTERM is killed with SIGKILL after grace_s
        p2 = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(p2.stdout.readline().strip(), "ready")
        p2.stdout.close()
        t0 = time.monotonic()
        lte_watch.terminate_child(p2, grace_s=0.25)
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(p2.poll())
        self.assertEqual(p2.returncode, -signal.SIGKILL)
        self.assertLess(elapsed, 2.5)

    def test_capture_loop_sigterm_cleanup_and_mid_capture_trim(self):
        """capture_loop() runs qcsuper via Popen, trims old ring files mid-capture, and cleans up on SIGTERM."""
        # Create a dummy qcsuper.py that writes its active pcap/dlf files and sleeps until SIGTERM
        dummy_qcs = os.path.join(lte_watch.QCS, "qcsuper.py")
        with open(dummy_qcs, "w") as f:
            f.write(
                "import sys, time\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                "with open(pcap, 'wb') as pf: pf.write(b'P' * 600)\n"
                "with open(dlf, 'wb') as df: df.write(b'D' * 600)\n"
                "time.sleep(30)\n"
            )

        # Seed older ring files that push total over CAP_BYTES
        old1 = os.path.join(lte_watch.RING, "cap_20200101_000001.pcap")
        old2 = os.path.join(lte_watch.RING, "cap_20200101_000002.pcap")
        with open(old1, "wb") as f:
            f.write(b"X" * 1000)
        with open(old2, "wb") as f:
            f.write(b"Y" * 1000)

        lte_watch.CAP_BYTES = 1500
        lte_watch.ROTATE_S = 30
        lte_watch.CAPTURE_POLL_S = 0.05
        lte_watch.TRIM_INTERVAL_S = 0.1
        lte_watch.TERM_GRACE_S = 1.0

        st = {}
        lock = threading.Lock()
        stop_ev = lte_watch._shutdown_event
        stop_ev.clear()

        cap_t = threading.Thread(
            target=lte_watch.capture_loop,
            args=(-1, st, lock, stop_ev),
            daemon=True,
        )
        cap_t.start()

        # Wait for dummy qcsuper to start and mid-capture trim_ring to run
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with lock:
                if st.get("ring_trimmed", 0) >= 2:
                    break
            time.sleep(0.05)

        with lock:
            self.assertGreaterEqual(st.get("ring_trimmed", 0), 2)
        self.assertFalse(os.path.exists(old1))
        self.assertFalse(os.path.exists(old2))
        # Active capture files must still exist (not deleted mid-capture)
        remaining = os.listdir(lte_watch.RING)
        self.assertTrue(any(name.endswith(".pcap") for name in remaining))
        self.assertTrue(any(name.endswith(".pcap.dlf") for name in remaining))

        # Trigger signal handler and confirm child + capture_loop exit promptly
        child = lte_watch._active_proc
        self.assertIsNotNone(child)
        lte_watch._handle_signal(signal.SIGTERM, None)
        cap_t.join(timeout=3.0)
        self.assertFalse(cap_t.is_alive())
        self.assertIsNotNone(child.poll(), "qcsuper child was not terminated on SIGTERM")

    def test_thread_safe_state_snapshots(self):
        """Concurrent st updates with write_state_loop() must not race or mutate live st."""
        # Seed existing STATE with fresh diag_decode_ts to ensure write_state() preserves it on disk
        # without mutating live st
        with open(lte_watch.STATE, "w") as f:
            json.dump(
                {
                    "diag_decode_ts": time.time(),
                    "cells": [{"pci": 123}],
                    "state": "DIAG_SIB_LIVE",
                    "rrc_logs_total": 42,
                },
                f,
            )

        lte_watch.STATE_INTERVAL_S = 0.01
        st = {"bytes": 0, "status": "INIT"}
        lock = threading.Lock()
        stop_ev = threading.Event()
        errors = []

        def mutator():
            try:
                for i in range(200):
                    with lock:
                        st["bytes"] = i
                        st[f"k_{i % 5}"] = i
                    time.sleep(0.001)
            except Exception as e:
                errors.append(e)

        writer_t = threading.Thread(
            target=lte_watch.write_state_loop,
            args=(st, lock, stop_ev),
            daemon=True,
        )
        mut_t = threading.Thread(target=mutator, daemon=True)
        writer_t.start()
        mut_t.start()
        mut_t.join(timeout=5.0)
        stop_ev.set()
        writer_t.join(timeout=2.0)

        self.assertEqual(errors, [])
        # Live st must not have been mutated by write_state() with decode-only fields
        self.assertNotIn("cells", st)
        self.assertNotIn("diag_decode_ts", st)
        with open(lte_watch.STATE) as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["cells"], [{"pci": 123}])
        self.assertEqual(on_disk["rrc_logs_total"], 42)

    def test_trim_ring_error_handling_and_active_cap_edge_case(self):
        """trim_ring() skips active files, handles unlink/listdir OSError, and avoids infinite loops."""
        lte_watch.CAP_BYTES = 500
        f_bad = os.path.join(lte_watch.RING, "cap_0001.pcap")
        f_old = os.path.join(lte_watch.RING, "cap_0002.pcap")
        f_act = os.path.join(lte_watch.RING, "cap_0003.pcap")
        for p, sz in ((f_bad, 400), (f_old, 400), (f_act, 600)):
            with open(p, "wb") as fh:
                fh.write(b"A" * sz)

        st = {}
        lock = threading.Lock()
        real_unlink = os.unlink

        def flaky_unlink(path):
            if os.path.basename(path) == "cap_0001.pcap":
                raise PermissionError(errno.EACCES, "denied", path)
            return real_unlink(path)

        with mock.patch("lte_watch.os.unlink", side_effect=flaky_unlink), \
             mock.patch("lte_watch.log"):
            lte_watch.trim_ring(st, st_lock=lock, active_files={"cap_0003.pcap"})

        # cap_0001 failed unlink (skipped without crash), cap_0002 was deleted, cap_0003 preserved
        # Even though remaining bytes (400 + 600 = 1000) > CAP_BYTES (500), loop terminated cleanly.
        self.assertTrue(os.path.exists(f_bad))
        self.assertFalse(os.path.exists(f_old))
        self.assertTrue(os.path.exists(f_act))
        self.assertEqual(st["ring_trimmed"], 1)

        # listdir OSError must not crash
        with mock.patch("lte_watch.os.listdir", side_effect=OSError(errno.EIO, "io error")), \
             mock.patch("lte_watch.log"):
            lte_watch.trim_ring(st, st_lock=lock)

    def test_capture_loop_rotates_on_rotate_s_timeout(self):
        """capture_loop() terminates qcsuper.py on ROTATE_S timeout and records (rotated)."""
        dummy_qcs = os.path.join(lte_watch.QCS, "qcsuper.py")
        with open(dummy_qcs, "w") as f:
            f.write("import time; time.sleep(30)\n")

        lte_watch.ROTATE_S = 0.2
        lte_watch.CAPTURE_POLL_S = 0.05
        lte_watch.TRIM_INTERVAL_S = 10.0
        lte_watch.TERM_GRACE_S = 1.0

        st = {}
        lock = threading.Lock()
        stop_ev = threading.Event()
        cap_t = threading.Thread(
            target=lte_watch.capture_loop,
            args=(-1, st, lock, stop_ev),
            daemon=True,
        )
        cap_t.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with lock:
                    if "(rotated)" in st.get("last_rotation", ""):
                        break
                time.sleep(0.05)
            with lock:
                self.assertIn("(rotated)", st.get("last_rotation", ""))
        finally:
            stop_ev.set()
            cap_t.join(timeout=3.0)
            self.assertFalse(cap_t.is_alive())


if __name__ == "__main__":
    unittest.main()
