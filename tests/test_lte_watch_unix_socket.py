import importlib.util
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

    def test_terminate_proc_sends_sigint_first(self):
        ready = os.path.join(self.tmpdir, "ready")
        marker = os.path.join(self.tmpdir, "sig")
        script = (
            "import signal, sys, time\n"
            "def h(signum, _):\n"
            "    open(sys.argv[2], 'w').write(str(signum))\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGINT, h)\n"
            "signal.signal(signal.SIGTERM, h)\n"
            "open(sys.argv[1], 'w').write('ok')\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", script, ready, marker])
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready))
            lte_watch._terminate_proc(proc, sigint_timeout=2.0, sigterm_timeout=2.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(proc.returncode, 0)
        with open(marker, "r", encoding="utf-8") as f:
            self.assertEqual(int(f.read().strip()), int(signal.SIGINT))

    def test_terminate_proc_falls_back_to_sigterm_when_sigint_ignored(self):
        ready = os.path.join(self.tmpdir, "ready_term")
        marker = os.path.join(self.tmpdir, "sig_term")
        script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "def h(signum, _):\n"
            "    open(sys.argv[2], 'w').write(str(signum))\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, h)\n"
            "open(sys.argv[1], 'w').write('ok')\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", script, ready, marker])
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready))
            t0 = time.monotonic()
            lte_watch._terminate_proc(proc, sigint_timeout=0.2, sigterm_timeout=2.0)
            elapsed = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(proc.returncode, 0)
        self.assertLess(elapsed, 2.0)
        with open(marker, "r", encoding="utf-8") as f:
            self.assertEqual(int(f.read().strip()), int(signal.SIGTERM))

    def test_terminate_proc_falls_back_to_sigkill_when_sigint_and_sigterm_ignored(self):
        ready = os.path.join(self.tmpdir, "ready_kill")
        script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "open(sys.argv[1], 'w').write('ok')\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", script, ready])
        try:
            deadline = time.monotonic() + 3.0
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready))
            t0 = time.monotonic()
            lte_watch._terminate_proc(proc, sigint_timeout=0.2, sigterm_timeout=0.2)
            elapsed = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(proc.returncode, -int(signal.SIGKILL))
        self.assertLess(elapsed, 2.0)

    def test_run_capture_window_delivers_sigint_when_parent_ignores_sigint(self):
        marker = os.path.join(self.tmpdir, "sigint_seen")
        script = (
            "import sys, time\n"
            "try:\n"
            "    time.sleep(30)\n"
            "except KeyboardInterrupt:\n"
            "    open(sys.argv[1], 'w').write('SIGINT')\n"
            "    sys.exit(0)\n"
        )
        prev = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            t0 = time.monotonic()
            rotated = lte_watch._run_capture_window(
                [sys.executable, "-c", script, marker],
                timeout_s=0.3,
                cwd=self.tmpdir,
            )
            elapsed = time.monotonic() - t0
        finally:
            signal.signal(signal.SIGINT, prev)

        self.assertTrue(rotated)
        self.assertLess(elapsed, 3.0)
        with open(marker, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "SIGINT")

    def test_stage2_service_uses_pgrep_instead_of_port_9999(self):
        script_path = os.path.join(REPO_ROOT, "boot", "stage2-service.sh")
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("pgrep -f lte_watch.py >/dev/null", content)
        self.assertNotIn(":9999", content)


if __name__ == "__main__":
    unittest.main()
