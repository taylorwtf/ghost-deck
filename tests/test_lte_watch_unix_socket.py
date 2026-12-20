import errno
import fcntl
import importlib.util
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LTE_DIR = os.path.join(REPO_ROOT, "deck", "lte")
if LTE_DIR not in sys.path:
    sys.path.insert(0, LTE_DIR)

import lte_watch


def _load_tcp_connector():
    """Load TcpConnector without requiring optional runtime-only deps like crcmod."""
    src_root = os.path.join(LTE_DIR, "qcsuper", "src")
    tcp_path = os.path.join(src_root, "qcsuper", "inputs", "tcp_connector.py")

    class _StubHdlcMixin:
        TRAILER_CHAR = b"\x7e"

        class InvalidFrameError(Exception):
            pass

        def hdlc_encapsulate(self, payload):
            return payload + self.TRAILER_CHAR

        def hdlc_decapsulate(self, payload):
            return payload[:-1]

    class _StubBaseInput:
        def __init__(self):
            self.dispatched = []

        def dispatch_received_diag_packet(self, msg):
            self.dispatched.append(msg)

    pkg_qcsuper = types.ModuleType("qcsuper")
    pkg_qcsuper.__path__ = [os.path.join(src_root, "qcsuper")]
    pkg_inputs = types.ModuleType("qcsuper.inputs")
    pkg_inputs.__path__ = [os.path.join(src_root, "qcsuper", "inputs")]
    mod_hdlc = types.ModuleType("qcsuper.inputs._hdlc_mixin")
    mod_hdlc.HdlcMixin = _StubHdlcMixin
    mod_base = types.ModuleType("qcsuper.inputs._base_input")
    mod_base.BaseInput = _StubBaseInput

    stubs = {
        "qcsuper": pkg_qcsuper,
        "qcsuper.inputs": pkg_inputs,
        "qcsuper.inputs._hdlc_mixin": mod_hdlc,
        "qcsuper.inputs._base_input": mod_base,
    }
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "qcsuper.inputs.tcp_connector", tcp_path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.TcpConnector


class TestLteWatchUnixSocket(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_watch_test_")
        self.sock_dir = os.path.join(self.tmpdir, "run_lte_watch")
        self.sock_path = os.path.join(self.sock_dir, "diag.sock")
        self.dev_sock, self.bridge_sock = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM
        )
        self.dev_sock.settimeout(1.0)
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.server_thread = None

    def tearDown(self):
        self.stop_event.set()
        if self.server_thread is not None:
            self.server_thread.join(timeout=2.0)
        for s in (self.dev_sock, self.bridge_sock):
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_bridge(self, st=None, allowed_uid=None):
        if st is None:
            st = {}
        self.server_thread = threading.Thread(
            target=lte_watch.serve_diag,
            kwargs={
                "fd": self.bridge_sock.fileno(),
                "st": st,
                "sock_path": self.sock_path,
                "allowed_uid": allowed_uid,
                "stop_event": self.stop_event,
                "ready_event": self.ready_event,
            },
            daemon=True,
        )
        self.server_thread.start()
        self.assertTrue(
            self.ready_event.wait(timeout=2.0), "serve_diag did not become ready"
        )
        return st

    def test_defaults_point_to_root_only_unix_socket(self):
        self.assertEqual(lte_watch.SOCK_DIR, "/run/lte_watch")
        self.assertEqual(lte_watch.SOCK_PATH, "/run/lte_watch/diag.sock")
        self.assertEqual(lte_watch.ALLOWED_UID, 0)
        self.assertFalse(hasattr(lte_watch, "PORT"))

    def test_socket_directory_0700_and_socket_file_0600(self):
        self._start_bridge(allowed_uid=os.geteuid())

        dir_stat = os.stat(self.sock_dir)
        self.assertTrue(stat.S_ISDIR(dir_stat.st_mode))
        self.assertEqual(stat.S_IMODE(dir_stat.st_mode), 0o700)

        sock_stat = os.stat(self.sock_path)
        self.assertTrue(stat.S_ISSOCK(sock_stat.st_mode))
        self.assertEqual(stat.S_IMODE(sock_stat.st_mode), 0o600)

    def test_stale_socket_file_is_unlinked_before_bind(self):
        os.makedirs(self.sock_dir, mode=0o755, exist_ok=True)
        with open(self.sock_path, "w", encoding="utf-8") as f:
            f.write("stale")

        self._start_bridge(allowed_uid=os.geteuid())

        self.assertEqual(stat.S_IMODE(os.stat(self.sock_dir).st_mode), 0o700)
        sock_stat = os.stat(self.sock_path)
        self.assertTrue(stat.S_ISSOCK(sock_stat.st_mode))
        self.assertEqual(stat.S_IMODE(sock_stat.st_mode), 0o600)

    def test_no_loopback_tcp_port_opened(self):
        created_families = []
        real_socket = socket.socket

        def _tracking_socket(family=socket.AF_INET, *args, **kwargs):
            created_families.append(family)
            return real_socket(family, *args, **kwargs)

        with mock.patch("lte_watch.socket.socket", side_effect=_tracking_socket):
            self._start_bridge(allowed_uid=os.geteuid())

        self.assertEqual(created_families, [socket.AF_UNIX])

        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", 9999), timeout=0.5)

    def test_non_root_peer_credentials_rejected_by_default(self):
        st = {}
        ctx = (
            mock.patch("lte_watch._get_peer_uid", return_value=1001)
            if os.geteuid() == 0
            else mock.MagicMock()
        )
        with ctx:
            self._start_bridge(st=st)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(1.0)
            try:
                client.connect(self.sock_path)
                self.dev_sock.sendall(b"AUDIT_DIAG_READ_PROBE\n")
                try:
                    client.sendall(b"AUDIT_DIAG_WRITE_PROBE\n")
                except OSError:
                    pass
                try:
                    received = client.recv(4096)
                except (ConnectionResetError, BrokenPipeError):
                    received = b""
                self.assertEqual(received, b"")
                self.assertNotIn(b"AUDIT_DIAG_READ_PROBE\n", received)
            finally:
                client.close()

        # Verify write probe never reached dev_sock
        rlist, _, _ = select.select([self.dev_sock], [], [], 0.2)
        self.assertEqual(rlist, [])
        self.assertEqual(st.get("bridge_clients", 0), 0)
        self.assertGreaterEqual(st.get("bridge_rejected_uid", 0), 1)

    def test_authorized_peer_bridges_bidirectionally(self):
        st = self._start_bridge(allowed_uid=os.geteuid())
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(1.0)
        try:
            client.connect(self.sock_path)
            self.dev_sock.sendall(b"DIAG_TO_CLIENT\n")
            self.assertEqual(client.recv(4096), b"DIAG_TO_CLIENT\n")

            client.sendall(b"CLIENT_TO_DIAG\n")
            self.assertEqual(self.dev_sock.recv(4096), b"CLIENT_TO_DIAG\n")
        finally:
            client.close()

        self.assertEqual(st.get("bridge_clients"), 1)
        self.assertGreaterEqual(st.get("bytes", 0), len(b"DIAG_TO_CLIENT\n"))

    def test_second_concurrent_client_rejected_and_released_after_disconnect(self):
        st = self._start_bridge(allowed_uid=os.geteuid())

        c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c1.settimeout(1.0)
        c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c2.settimeout(1.0)
        c3 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c3.settimeout(1.0)
        try:
            c1.connect(self.sock_path)
            # Confirm c1 is actively bridging
            c1.sendall(b"PING1\n")
            self.assertEqual(self.dev_sock.recv(4096), b"PING1\n")

            # Second concurrent client must be rejected immediately
            c2.connect(self.sock_path)
            self.assertEqual(c2.recv(4096), b"")
            self.assertGreaterEqual(st.get("bridge_rejected_busy", 0), 1)
            self.assertEqual(st.get("bridge_clients"), 1)
        finally:
            c2.close()
            c1.close()

        # Wait briefly for bridge thread to release single-client lock
        deadline = time.time() + 2.0
        connected = False
        while time.time() < deadline:
            try:
                c3.connect(self.sock_path)
                c3.sendall(b"PING3\n")
                if self.dev_sock.recv(4096) == b"PING3\n":
                    connected = True
                    break
            except OSError:
                c3.close()
                c3 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c3.settimeout(1.0)
                time.sleep(0.05)
        try:
            self.assertTrue(connected, "Lock was not released after first client closed")
            self.assertEqual(st.get("bridge_clients"), 2)
        finally:
            c3.close()

    def test_tcp_connector_supports_unix_and_tcp(self):
        TcpConnector = _load_tcp_connector()
        self._start_bridge(allowed_uid=os.geteuid())

        conn = TcpConnector("unix:" + self.sock_path)
        try:
            self.assertEqual(conn.socket.family, socket.AF_UNIX)
            conn.send_request(0x00, b"HELLO")
            self.assertEqual(self.dev_sock.recv(4096), b"\x00HELLO\x7e")
        finally:
            conn.socket.close()

        # Also verify TCP host:port support remains intact
        tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_srv.bind(("127.0.0.1", 0))
        tcp_srv.listen(1)
        port = tcp_srv.getsockname()[1]
        accepted = []

        def _accept_one():
            peer, _ = tcp_srv.accept()
            accepted.append(peer)

        t = threading.Thread(target=_accept_one, daemon=True)
        t.start()
        try:
            tcp_conn = TcpConnector(f"127.0.0.1:{port}")
            try:
                self.assertEqual(tcp_conn.socket.family, socket.AF_INET)
                t.join(timeout=1.0)
                self.assertEqual(len(accepted), 1)
            finally:
                tcp_conn.socket.close()
        finally:
            for p in accepted:
                p.close()
            tcp_srv.close()

    def test_capture_window_reaps_subprocess_on_rotation_timeout(self):
        t0 = time.time()
        rotated = lte_watch._run_capture_window(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_s=0.3,
            cwd=self.tmpdir,
        )
        elapsed = time.time() - t0
        self.assertTrue(rotated)
        self.assertLess(elapsed, 3.0)

    def test_stage2_service_uses_pgrep_instead_of_port_9999(self):
        script_path = os.path.join(REPO_ROOT, "boot", "stage2-service.sh")
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("pgrep -f lte_watch.py >/dev/null", content)
        self.assertNotIn(":9999", content)


class TestLteWatchLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_watch_lifecycle_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.state_file = os.path.join(self.tmpdir, "lte_state.json")
        self.sock_dir = os.path.join(self.tmpdir, "run_lte_watch")
        self.sock_path = os.path.join(self.sock_dir, "diag.sock")
        self.qcs_dir = os.path.join(self.tmpdir, "qcsuper")
        os.makedirs(self.qcs_dir, exist_ok=True)
        self.dev_sock, self.bridge_sock = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM
        )
        self.dev_sock.settimeout(1.0)

    def tearDown(self):
        for s in (self.dev_sock, self.bridge_sock):
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_open_diag_lock_contention_real_flock_and_errnos(self):
        diag_file = os.path.join(self.tmpdir, "fake_diag")
        with open(diag_file, "wb") as f:
            f.write(b"\x00")

        holder_fd = os.open(diag_file, os.O_RDWR)
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(lte_watch, "DIAG", diag_file), \
                 mock.patch.object(lte_watch.subprocess, "run") as mock_run:
                res = lte_watch.open_diag()
            self.assertIs(res, lte_watch.DIAG_LOCK_HELD)
            mock_run.assert_not_called()
        finally:
            os.close(holder_fd)

        # Also verify explicit BlockingIOError, EAGAIN, EWOULDBLOCK, and EACCES
        for err in (
            BlockingIOError("locked"),
            OSError(errno.EAGAIN, "Resource temporarily unavailable"),
            OSError(errno.EWOULDBLOCK, "Operation would block"),
            OSError(errno.EACCES, "Permission denied"),
        ):
            with self.subTest(err=err):
                opened_fd = os.open(diag_file, os.O_RDWR)
                with mock.patch.object(lte_watch.os, "open", return_value=opened_fd), \
                     mock.patch.object(lte_watch.fcntl, "flock", side_effect=err), \
                     mock.patch.object(lte_watch.subprocess, "run") as mock_run:
                    res = lte_watch.open_diag()
                self.assertIs(res, lte_watch.DIAG_LOCK_HELD)
                mock_run.assert_not_called()
                with self.assertRaises(OSError) as cm:
                    os.fstat(opened_fd)
                self.assertEqual(cm.exception.errno, errno.EBADF)

    def test_main_exits_cleanly_on_lock_contention_without_touching_state_or_sock(self):
        diag_file = os.path.join(self.tmpdir, "fake_diag")
        with open(diag_file, "wb") as f:
            f.write(b"\x00")

        existing_state = {"status": "CAPTURE_ARMED", "diag_open": True, "bytes": 4096}
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(existing_state, f)

        os.makedirs(self.sock_dir, mode=0o700, exist_ok=True)
        with open(self.sock_path, "w", encoding="utf-8") as f:
            f.write("active-socket-marker")

        holder_fd = os.open(diag_file, os.O_RDWR)
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(lte_watch, "DIAG", diag_file), \
                 mock.patch.object(lte_watch, "STATE", self.state_file), \
                 mock.patch.object(lte_watch, "RING", self.ring_dir), \
                 mock.patch.object(lte_watch, "SOCK_PATH", self.sock_path), \
                 mock.patch.object(lte_watch.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as cm:
                    lte_watch.main()
            self.assertEqual(cm.exception.code, 0)
            mock_run.assert_not_called()
        finally:
            os.close(holder_fd)

        # Active state file and active diag.sock must remain untouched
        with open(self.state_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), existing_state)
        self.assertTrue(os.path.exists(self.sock_path))
        with open(self.sock_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "active-socket-marker")

    def test_open_diag_preserves_retry_and_sigterm_stops_during_retries(self):
        # 1. os.open() failure retries with pkill -f hq_ftm and succeeds on 2nd attempt
        diag_file = os.path.join(self.tmpdir, "fake_diag_retry")
        with open(diag_file, "wb") as f:
            f.write(b"\x00")
        real_open = os.open
        attempts = {"n": 0}

        def _flaky_open(path, flags, *args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(lte_watch, "DIAG", diag_file), \
             mock.patch.object(lte_watch.os, "open", side_effect=_flaky_open), \
             mock.patch.object(lte_watch.subprocess, "run") as mock_run, \
             mock.patch.object(lte_watch.time, "sleep"):
            fd = lte_watch.open_diag()
        try:
            self.assertIsInstance(fd, int)
            self.assertEqual(attempts["n"], 2)
            mock_run.assert_called_once_with(["pkill", "-f", "hq_ftm"])
        finally:
            if isinstance(fd, int):
                os.close(fd)

        # 2. SIGTERM during open_diag() retries exits 0 with status STOPPED
        retry_started = threading.Event()

        def _always_busy(path, flags, *args, **kwargs):
            retry_started.set()
            raise OSError(errno.EBUSY, "Device or resource busy")

        def _send_sigterm():
            if retry_started.wait(timeout=2.0):
                time.sleep(0.05)
                os.kill(os.getpid(), signal.SIGTERM)

        sender = threading.Thread(target=_send_sigterm, daemon=True)
        sender.start()
        with mock.patch.object(lte_watch, "DIAG", diag_file), \
             mock.patch.object(lte_watch, "STATE", self.state_file), \
             mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch.os, "open", side_effect=_always_busy), \
             mock.patch.object(lte_watch.subprocess, "run"):
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()
        sender.join(timeout=2.0)

        self.assertEqual(cm.exception.code, 0)
        with open(self.state_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["status"], "STOPPED")
        self.assertFalse(saved["diag_open"])

    def _assert_graceful_signal_shutdown(self, sig):
        pid_file = os.path.join(self.tmpdir, "qcsuper_child.pid")
        connected_file = os.path.join(self.tmpdir, "qcsuper_connected")
        stub_qcs = os.path.join(self.qcs_dir, "qcsuper.py")
        with open(stub_qcs, "w", encoding="utf-8") as f:
            f.write(
                "import os, socket, sys, time\n"
                "sock_arg = sys.argv[sys.argv.index('--tcp') + 1]\n"
                "sock_path = sock_arg.split('unix:', 1)[1]\n"
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                "s.connect(sock_path)\n"
                f"with open({pid_file!r}, 'w') as pf: pf.write(str(os.getpid()))\n"
                f"with open({connected_file!r}, 'w') as cf: cf.write('ok')\n"
                "time.sleep(30)\n"
            )

        dup_fd = os.dup(self.bridge_sock.fileno())

        def _deliver_signal():
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if os.path.exists(connected_file):
                    break
                time.sleep(0.02)
            os.kill(os.getpid(), sig)

        sender = threading.Thread(target=_deliver_signal, daemon=True)
        sender.start()

        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "STATE", self.state_file), \
             mock.patch.object(lte_watch, "SOCK_PATH", self.sock_path), \
             mock.patch.object(lte_watch, "QCS", self.qcs_dir), \
             mock.patch.object(lte_watch, "ALLOWED_UID", os.geteuid()), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"):
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()
        sender.join(timeout=2.0)

        self.assertEqual(cm.exception.code, 0)
        self.assertTrue(os.path.exists(connected_file), "stub qcsuper never connected to diag.sock")
        self.assertFalse(os.path.lexists(self.sock_path), "diag.sock was not cleaned up")

        with open(pid_file, "r", encoding="utf-8") as f:
            child_pid = int(f.read().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

        with self.assertRaises(OSError) as fd_err:
            os.fstat(dup_fd)
        self.assertEqual(fd_err.exception.errno, errno.EBADF)

        with open(self.state_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["status"], "STOPPED")
        self.assertFalse(saved["diag_open"])

    def test_sigterm_graceful_cleanup_removes_sock_and_terminates_child(self):
        self._assert_graceful_signal_shutdown(signal.SIGTERM)

    def test_sigint_graceful_cleanup_removes_sock_and_terminates_child(self):
        self._assert_graceful_signal_shutdown(signal.SIGINT)

    def test_ready_event_gates_capture_loop_startup(self):
        dup_fd = os.dup(self.bridge_sock.fileno())
        events = []

        def _delayed_serve_diag(fd, st, stop_event=None, ready_event=None, exit_event=None, **kwargs):
            time.sleep(0.15)
            events.append("ready")
            if ready_event is not None:
                ready_event.set()
            if stop_event is not None:
                stop_event.wait(timeout=2.0)
            if exit_event is not None:
                exit_event.set()

        def _fake_capture_loop(fd, st, stop_event=None):
            events.append("capture")
            os.kill(os.getpid(), signal.SIGTERM)
            if stop_event is not None:
                stop_event.wait(timeout=2.0)

        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "STATE", self.state_file), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch, "serve_diag", side_effect=_delayed_serve_diag), \
             mock.patch.object(lte_watch, "capture_loop", side_effect=_fake_capture_loop):
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()

        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(events, ["ready", "capture"])

    def test_ready_event_skips_capture_loop_on_early_bridge_exit_or_sigterm(self):
        # 1. Early bridge_exit before ready_event => skip capture_loop, DIAG_FAILED, exit 1
        dup_fd1 = os.dup(self.bridge_sock.fileno())

        def _early_exit_serve_diag(fd, st, exit_event=None, **kwargs):
            st["diag_error"] = "bind_failed"
            if exit_event is not None:
                exit_event.set()

        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "STATE", self.state_file), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd1), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch, "serve_diag", side_effect=_early_exit_serve_diag), \
             mock.patch.object(lte_watch, "capture_loop") as mock_capture:
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()

        self.assertEqual(cm.exception.code, 1)
        mock_capture.assert_not_called()
        with open(self.state_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["status"], "DIAG_FAILED")
        self.assertFalse(saved["diag_open"])

        # 2. SIGTERM while waiting for ready_event => skip capture_loop, STOPPED, exit 0
        dup_fd2 = os.dup(self.bridge_sock.fileno())
        serve_started = threading.Event()

        def _slow_serve_diag(fd, st, stop_event=None, exit_event=None, **kwargs):
            serve_started.set()
            if stop_event is not None:
                stop_event.wait(timeout=2.0)
            if exit_event is not None:
                exit_event.set()

        def _send_sigterm():
            if serve_started.wait(timeout=2.0):
                time.sleep(0.05)
                os.kill(os.getpid(), signal.SIGTERM)

        sender = threading.Thread(target=_send_sigterm, daemon=True)
        sender.start()
        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "STATE", self.state_file), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd2), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch, "serve_diag", side_effect=_slow_serve_diag), \
             mock.patch.object(lte_watch, "capture_loop") as mock_capture:
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()
        sender.join(timeout=2.0)

        self.assertEqual(cm.exception.code, 0)
        mock_capture.assert_not_called()
        with open(self.state_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["status"], "STOPPED")
        self.assertFalse(saved["diag_open"])


if __name__ == "__main__":
    unittest.main()
