#!/usr/bin/env python3
"""Tests for Ghost Deck LTE DIAG TCP bridge, QCSuper TcpConnector, and adb_bridge.c."""

import errno
import importlib.util
import logging
import os
import re
import socket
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
TCP_CONNECTOR_PATH = os.path.join(
    LTE_DIR, "qcsuper", "src", "qcsuper", "inputs", "tcp_connector.py"
)
ADB_BRIDGE_C_PATH = os.path.join(
    LTE_DIR, "qcsuper", "src", "qcsuper", "inputs", "adb_bridge", "adb_bridge.c"
)

sys.path.insert(0, LTE_DIR)
import lte_watch  # noqa: E402


def _load_tcp_connector_module():
    """Load tcp_connector.py without requiring optional crcmod in minimal environments."""
    pkg_names = [
        "qcsuper",
        "qcsuper.inputs",
        "qcsuper.inputs._hdlc_mixin",
        "qcsuper.inputs._base_input",
    ]
    saved = {name: sys.modules.get(name) for name in pkg_names}
    try:
        qcsuper_pkg = types.ModuleType("qcsuper")
        qcsuper_pkg.__path__ = []
        inputs_pkg = types.ModuleType("qcsuper.inputs")
        inputs_pkg.__path__ = []

        hdlc_mod = types.ModuleType("qcsuper.inputs._hdlc_mixin")

        class _StubHdlcMixin:
            TRAILER_CHAR = b"\x7e"

            class InvalidFrameError(Exception):
                pass

            def hdlc_encapsulate(self, payload):
                return payload + self.TRAILER_CHAR

            def hdlc_decapsulate(self, payload):
                if not payload.endswith(self.TRAILER_CHAR):
                    raise self.InvalidFrameError("missing trailer")
                return payload[:-1]

        hdlc_mod.HdlcMixin = _StubHdlcMixin

        base_mod = types.ModuleType("qcsuper.inputs._base_input")

        class _StubBaseInput:
            def __init__(self):
                self.dispatched = []

            def dispatch_received_diag_packet(self, msg):
                self.dispatched.append(msg)

        base_mod.BaseInput = _StubBaseInput

        sys.modules["qcsuper"] = qcsuper_pkg
        sys.modules["qcsuper.inputs"] = inputs_pkg
        sys.modules["qcsuper.inputs._hdlc_mixin"] = hdlc_mod
        sys.modules["qcsuper.inputs._base_input"] = base_mod

        spec = importlib.util.spec_from_file_location(
            "qcsuper.inputs.tcp_connector", TCP_CONNECTOR_PATH
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


class TestLteWatchBridge(unittest.TestCase):
    def setUp(self):
        self._orig_port = lte_watch.PORT
        lte_watch.PORT = 0
        self.stop_event = threading.Event()
        self.st = {}
        self.diag_local, self.diag_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.diag_local.setblocking(False)
        self.diag_peer.setblocking(True)
        self.diag_peer.settimeout(2.0)

        self.bridge_thread = threading.Thread(
            target=lte_watch.serve_diag,
            args=(self.diag_local.fileno(), self.st, self.stop_event),
            daemon=True,
        )
        self.bridge_thread.start()

        deadline = time.monotonic() + 3.0
        while "bridge_port" not in self.st and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn("bridge_port", self.st, "Bridge failed to bind and publish port")
        self.port = self.st["bridge_port"]

    def tearDown(self):
        self.stop_event.set()
        self.bridge_thread.join(timeout=3.0)
        for sock in (self.diag_local, self.diag_peer):
            try:
                sock.close()
            except OSError:
                pass
        lte_watch.PORT = self._orig_port

    def test_bridge_nonblock_idle_survives(self):
        """Idle non-blocking /dev/diag must not drop the TCP client or emit synthetic traffic."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as client:
            client.settimeout(0.35)
            # Idle period: no data from diag, client must NOT see EOF or synthetic data
            with self.assertRaises(socket.timeout):
                data = client.recv(4096)
                self.fail(f"Expected idle timeout, got {data!r}")

            # Now emit real DIAG bytes from the modem side
            payload = b"\x10\x00\x78\x00\x01\x7e"
            self.diag_peer.sendall(payload)

            client.settimeout(2.0)
            received = client.recv(4096)
            self.assertEqual(received, payload)
            self.assertEqual(self.st.get("bytes"), len(payload))

            # Bidirectional: client command -> diag fd
            cmd = b"\x00\x78\xf0\x7e"
            client.sendall(cmd)
            self.assertEqual(self.diag_peer.recv(4096), cmd)

    def test_bridge_single_client_ownership_and_no_orphan_threads(self):
        """A second client cleanly closes the prior client and spawns zero extra threads."""
        base_threads = threading.active_count()

        c1 = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
        try:
            c1.settimeout(2.0)
            self.diag_peer.sendall(b"frame1\x7e")
            self.assertEqual(c1.recv(4096), b"frame1\x7e")

            c2 = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            try:
                c2.settimeout(2.0)
                # Prior client must observe clean EOF
                self.assertEqual(c1.recv(4096), b"")

                # Subsequent frames go exclusively to c2
                self.diag_peer.sendall(b"frame2\x7e")
                self.assertEqual(c2.recv(4096), b"frame2\x7e")
                self.assertEqual(self.st.get("bridge_clients"), 2)
                self.assertEqual(threading.active_count(), base_threads)
            finally:
                c2.close()
        finally:
            c1.close()

    def test_bridge_closes_client_on_shutdown(self):
        """Stopping serve_diag explicitly closes the active client socket."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as client:
            client.settimeout(2.0)
            self.diag_peer.sendall(b"ping\x7e")
            self.assertEqual(client.recv(4096), b"ping\x7e")

            self.stop_event.set()
            self.bridge_thread.join(timeout=3.0)
            self.assertFalse(self.bridge_thread.is_alive())
            self.assertEqual(client.recv(4096), b"")


class TestTcpConnectorEof(unittest.TestCase):
    def setUp(self):
        self.mod = _load_tcp_connector_module()

    def _run_server_and_connector(self, server_fn):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _serve():
            try:
                conn, _ = srv.accept()
                try:
                    server_fn(conn)
                finally:
                    conn.close()
            finally:
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        conn = self.mod.TcpConnector(f"127.0.0.1:{port}")
        return conn, t

    def test_tcp_connector_exits_on_eof(self):
        """TcpConnector.read_loop() logs an error and returns promptly on peer EOF."""
        connector, srv_thread = self._run_server_and_connector(lambda c: None)
        try:
            with mock.patch.object(self.mod, "error") as mock_error:
                done = threading.Event()

                def _run():
                    connector.read_loop()
                    done.set()

                reader = threading.Thread(target=_run, daemon=True)
                reader.start()
                self.assertTrue(
                    done.wait(timeout=2.0),
                    "TcpConnector.read_loop() spun instead of exiting on TCP EOF",
                )
                reader.join(timeout=1.0)
                mock_error.assert_called_once()
        finally:
            connector.socket.close()
            srv_thread.join(timeout=2.0)

    def test_tcp_connector_dispatches_frame_then_exits_on_eof(self):
        """TcpConnector processes complete frames, then exits cleanly on subsequent EOF."""
        connector, srv_thread = self._run_server_and_connector(
            lambda c: c.sendall(b"\x01\x02\x03\x7e\x04\x05")
        )
        try:
            with mock.patch.object(self.mod, "error") as mock_error:
                connector.read_loop()
                self.assertEqual(connector.dispatched, [b"\x01\x02\x03"])
                mock_error.assert_called_once()
        finally:
            connector.socket.close()
            srv_thread.join(timeout=2.0)


class TestAdbBridgeFdTableIntegrity(unittest.TestCase):
    def test_adb_bridge_source_fixes_present(self):
        """Verify adb_bridge.c enforces >= FDS_LEN, closes fds, uses memmove, and decrements i."""
        with open(ADB_BRIDGE_C_PATH, "r", encoding="utf-8") as fh:
            src = fh.read()

        self.assertNotIn("number_fds > FDS_LEN", src)
        self.assertIn("number_fds >= FDS_LEN", src)
        self.assertIn("close(client);", src)

        remove_section = src.split("remove_fd:", 1)[1]
        self.assertIn("close(some_fd.fd);", remove_section)
        self.assertIn(
            "memmove(&fds[i], &fds[i + 1], sizeof(fds[0]) * (number_fds - i - 1));",
            remove_section,
        )
        self.assertNotIn("memcpy(&fds[i]", remove_section)
        self.assertIn("number_fds--;", remove_section)
        self.assertIn("i--;", remove_section)

    def test_adb_bridge_fd_table_behavior_compiled(self):
        """Compile and run a C harness mirroring adb_bridge.c capacity and remove_fd logic."""
        c_code = r"""
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define TEST_FDS_LEN 4

static int is_closed(int fd) {
    return fcntl(fd, F_GETFD) == -1 && errno == EBADF;
}

int main(void) {
    struct pollfd fds[TEST_FDS_LEN];
    memset(fds, 0, sizeof(fds));
    int number_fds = 0;

    int pipes[5][2];
    for (int k = 0; k < 5; k++) {
        assert(pipe(pipes[k]) == 0);
    }

    // Slot 0: server
    fds[0].fd = pipes[0][0];
    fds[0].events = POLLIN;
    number_fds = 1;

    // Accept clients up to TEST_FDS_LEN (3 clients + 1 server = 4)
    for (int k = 1; k <= 4; k++) {
        int client = pipes[k][0];
        if (number_fds >= TEST_FDS_LEN) {
            close(client);
            continue;
        }
        fds[number_fds].fd = client;
        fds[number_fds].events = POLLIN;
        fds[number_fds].revents = 0;
        number_fds++;
    }

    assert(number_fds == TEST_FDS_LEN);
    // 4th client (pipes[4][0]) must have been rejected and closed
    assert(is_closed(pipes[4][0]));
    // First 3 clients must still be open
    assert(!is_closed(pipes[1][0]));
    assert(!is_closed(pipes[2][0]));
    assert(!is_closed(pipes[3][0]));

    // Simulate poll pass where client at index 1 disconnects AND client at index 2 is also ready
    fds[0].revents = 0;
    fds[1].revents = POLLIN;
    fds[2].revents = POLLIN;
    fds[3].revents = 0;

    int processed_client2 = 0;
    for (int i = 0; i < number_fds; i++) {
        struct pollfd some_fd = fds[i];
        if (!(some_fd.revents & POLLIN)) {
            continue;
        }
        if (some_fd.fd == pipes[1][0]) {
            close(some_fd.fd);
            if (i < number_fds - 1) {
                memmove(&fds[i], &fds[i + 1], sizeof(fds[0]) * (number_fds - i - 1));
            }
            number_fds--;
            i--;
        } else if (some_fd.fd == pipes[2][0]) {
            processed_client2 = 1;
        }
    }

    assert(processed_client2 == 1);
    assert(number_fds == 3);
    assert(is_closed(pipes[1][0]));
    assert(fds[0].fd == pipes[0][0]);
    assert(fds[1].fd == pipes[2][0]);
    assert(fds[2].fd == pipes[3][0]);

    // Remove last element (index 2 -> pipes[3][0])
    {
        int i = 2;
        struct pollfd some_fd = fds[i];
        close(some_fd.fd);
        if (i < number_fds - 1) {
            memmove(&fds[i], &fds[i + 1], sizeof(fds[0]) * (number_fds - i - 1));
        }
        number_fds--;
        i--;
    }
    assert(number_fds == 2);
    assert(is_closed(pipes[3][0]));
    assert(fds[1].fd == pipes[2][0]);

    // Cleanup remaining open descriptors
    close(pipes[0][0]);
    close(pipes[2][0]);
    for (int k = 0; k < 5; k++) {
        close(pipes[k][1]);
    }
    return 0;
}
"""
        with tempfile.TemporaryDirectory(prefix="adb_bridge_test_") as tmpdir:
            src_path = os.path.join(tmpdir, "harness.c")
            bin_path = os.path.join(tmpdir, "harness")
            with open(src_path, "w", encoding="utf-8") as fh:
                fh.write(c_code)
            subprocess.run(
                ["gcc", "-std=c99", "-Wall", "-Wextra", "-Werror", src_path, "-o", bin_path],
                check=True,
            )
            subprocess.run([bin_path], check=True)


if __name__ == "__main__":
    unittest.main()
