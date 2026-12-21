#!/usr/bin/env python3
"""Regression tests for hardened adb_bridge.c, adb.py, and the vendored ARM64 binary."""

import functools
import importlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")
ADB_BRIDGE_DIR = os.path.join(QCSUPER_SRC_DIR, "qcsuper", "inputs", "adb_bridge")
ADB_BRIDGE_C = os.path.join(ADB_BRIDGE_DIR, "adb_bridge.c")
ADB_BRIDGE_BIN = os.path.join(ADB_BRIDGE_DIR, "adb_bridge")


class _StubModule(types.ModuleType):
    def __getattr__(self, name):
        if name == "mkCrcFun":
            return lambda *args, **kwargs: (lambda data: 0)
        return type(name, (Exception,), {}) if name.endswith("Error") else mock.MagicMock()


def _missing_qcsuper_dependency_stubs():
    stubs = {}
    for mod_name in ("serial", "usb", "usb.core", "usb.util", "crcmod"):
        if mod_name in sys.modules:
            continue
        try:
            importlib.import_module(mod_name)
        except ImportError:
            stubs[mod_name] = _StubModule(mod_name)
    if "usb" in stubs and "usb.core" in stubs:
        stubs["usb"].core = stubs["usb.core"]
    if "usb" in stubs and "usb.util" in stubs:
        stubs["usb"].util = stubs["usb.util"]
    return stubs


C_HARNESS_SOURCE = r"""
#define ADB_BRIDGE_TESTING 1
#include "adb_bridge.c"

static void reset_state(void) {
    memset(fds, 0, sizeof(fds));
    number_fds = 1;
    fds[0].fd = -1;
    fds[0].events = POLLIN;
    fds[0].revents = 0;
    use_mdm = 0;
}

static int is_fd_closed(int fd) {
    return fcntl(fd, F_GETFD) == -1 && errno == EBADF;
}

static void test_remove_fd_closes_and_shifts_over_half_full(void) {
    reset_state();

    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);

    /* Populate 3000 slots (> FDS_LEN / 2) to catch the old (FDS_LEN - number_fds) bug */
    number_fds = 3000;
    fds[1].fd = sv[0];
    fds[1].events = POLLIN;
    fds[1].revents = 0;
    for (int i = 2; i < number_fds; i++) {
        fds[i].fd = 10000 + i;
        fds[i].events = POLLIN;
        fds[i].revents = 0;
    }

    pthread_mutex_lock(&fdset_mutex);
    remove_fd_locked(1);
    pthread_mutex_unlock(&fdset_mutex);

    assert(is_fd_closed(sv[0]));
    assert(number_fds == 2999);
    for (int i = 1; i < number_fds; i++) {
        assert(fds[i].fd == 10000 + i + 1);
    }
    assert(fds[number_fds].fd == -1);
    close(sv[1]);
}

static void test_add_client_rejects_at_fds_len(void) {
    reset_state();
    number_fds = FDS_LEN;

    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);

    int rc = add_client_fd(sv[0]);
    assert(rc == -1);
    assert(number_fds == FDS_LEN);
    assert(is_fd_closed(sv[0]));
    close(sv[1]);
}

static void test_poll_events_remove_hup_err_nval_without_skipping_next(void) {
    reset_state();

    int sv_hup[2], sv_err[2], sv_ok[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv_hup) == 0);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv_err) == 0);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv_ok) == 0);

    int diag_pipe[2];
    assert(pipe(diag_pipe) == 0);
    diag_fd = diag_pipe[1];

    assert(add_client_fd(sv_hup[0]) == 0);
    assert(add_client_fd(sv_err[0]) == 0);
    assert(add_client_fd(sv_ok[0]) == 0);
    /* Also add a POLLNVAL slot */
    int nval_fd = dup(sv_ok[0]);
    assert(nval_fd >= 0);
    close(nval_fd);
    assert(add_client_fd(nval_fd) == 0);
    assert(number_fds == 5);

    /* Send data from sv_ok peer so it has readable payload */
    const char payload[] = "PING";
    assert(write(sv_ok[1], payload, sizeof(payload) - 1) == (ssize_t)(sizeof(payload) - 1));

    fds[1].revents = POLLHUP;
    fds[2].revents = POLLERR;
    fds[3].revents = POLLIN;
    fds[4].revents = POLLNVAL;

    char* buf = calloc(1, BUFFER_LEN);
    assert(buf != NULL);
    *(uint32_t*)buf = USER_SPACE_DATA_TYPE;

    handle_poll_events(-1, buf);

    /* sv_hup[0], sv_err[0], and nval_fd must all be removed and closed; sv_ok[0] remains at index 1 */
    assert(is_fd_closed(sv_hup[0]));
    assert(is_fd_closed(sv_err[0]));
    assert(!is_fd_closed(sv_ok[0]));
    assert(number_fds == 2);
    assert(fds[1].fd == sv_ok[0]);

    /* Verify sv_ok's POLLIN event was NOT skipped after removing indices 1 and 2 */
    char diag_out[32] = {0};
    ssize_t n = read(diag_pipe[0], diag_out, sizeof(diag_out));
    assert(n == 4 + 4);
    uint32_t dt = 0;
    memcpy(&dt, diag_out, 4);
    assert(dt == USER_SPACE_DATA_TYPE);
    assert(memcmp(diag_out + 4, "PING", 4) == 0);

    free(buf);
    close(sv_hup[1]);
    close(sv_err[1]);
    close(sv_ok[0]);
    close(sv_ok[1]);
    close(diag_pipe[0]);
    close(diag_pipe[1]);
}

static void test_process_diag_packet_rejects_short_and_high_bit_lengths(void) {
    reset_state();

    char buf[64];
    memset(buf, 0, sizeof(buf));

    /* Short reads (< 8 bytes) */
    assert(process_diag_packet(buf, 0) == -1);
    assert(process_diag_packet(buf, 3) == -1);

    uint32_t dt = USER_SPACE_DATA_TYPE;
    memcpy(buf, &dt, 4);
    assert(process_diag_packet(buf, 4) == -1);
    assert(process_diag_packet(buf, 7) == -1);

    /* Non-USER_SPACE_DATA_TYPE is ignored cleanly */
    uint32_t other_dt = MSG_MASKS_TYPE;
    memcpy(buf, &other_dt, 4);
    assert(process_diag_packet(buf, 4) == 0);

    /* High-bit msg_length (0x80000000 and 0xffffffff) must be rejected without signed wraparound */
    memcpy(buf, &dt, 4);
    uint32_t nb_msgs = 1;
    memcpy(buf + 4, &nb_msgs, 4);

    uint32_t bad_len1 = 0x80000000U;
    memcpy(buf + 8, &bad_len1, 4);
    assert(process_diag_packet(buf, 16) == -1);

    uint32_t bad_len2 = 0xffffffffU;
    memcpy(buf + 8, &bad_len2, 4);
    assert(process_diag_packet(buf, 16) == -1);

    /* Length slightly larger than remaining bytes */
    uint32_t too_big = 5;
    memcpy(buf + 8, &too_big, 4);
    assert(process_diag_packet(buf, 16) == -1);
}

static void test_process_diag_packet_survives_sigpipe_and_broadcasts(void) {
    reset_state();

    /* Deliberately keep default SIGPIPE handler to prove MSG_NOSIGNAL prevents termination */
    signal(SIGPIPE, SIG_DFL);

    int sv_dead[2], sv_live[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv_dead) == 0);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv_live) == 0);

    /* Close peer of sv_dead so sending to sv_dead[0] triggers EPIPE / SIGPIPE if unguarded */
    close(sv_dead[1]);

    assert(add_client_fd(sv_dead[0]) == 0);
    assert(add_client_fd(sv_live[0]) == 0);

    char pkt[64];
    memset(pkt, 0, sizeof(pkt));
    uint32_t dt = USER_SPACE_DATA_TYPE;
    uint32_t nb_msgs = 2;
    uint32_t len1 = 5;
    uint32_t len2 = 4;
    memcpy(pkt + 0, &dt, 4);
    memcpy(pkt + 4, &nb_msgs, 4);
    memcpy(pkt + 8, &len1, 4);
    memcpy(pkt + 12, "HELLO", 5);
    memcpy(pkt + 17, &len2, 4);
    memcpy(pkt + 21, "DIAG", 4);

    assert(process_diag_packet(pkt, 25) == 0);

    char out[32] = {0};
    ssize_t n = read(sv_live[1], out, sizeof(out));
    assert(n == 9);
    assert(memcmp(out, "HELLODIAG", 9) == 0);

    close(sv_dead[0]);
    close(sv_live[0]);
    close(sv_live[1]);
}

int main(void) {
    (void)enable_logging;
    (void)mode;
    (void)real_pthread_create;
    test_remove_fd_closes_and_shifts_over_half_full();
    test_add_client_rejects_at_fds_len();
    test_poll_events_remove_hup_err_nval_without_skipping_next();
    test_process_diag_packet_rejects_short_and_high_bit_lengths();
    test_process_diag_packet_survives_sigpipe_and_broadcasts();
    printf("ALL_C_TESTS_PASSED\n");
    return 0;
}
"""


class TestAdbBridgeC(unittest.TestCase):
    def test_host_compilers_pass_wall_wextra_werror(self):
        compilers = [c for c in ("gcc", "clang") if shutil.which(c)]
        self.assertTrue(compilers, "Expected at least one of gcc or clang on host")

        with tempfile.TemporaryDirectory(prefix="adb_bridge_cc_") as tmpdir:
            for cc in compilers:
                obj_path = os.path.join(tmpdir, f"adb_bridge_{cc}.o")
                res = subprocess.run(
                    [cc, "-c", "-std=c99", "-Wall", "-Wextra", "-Werror", ADB_BRIDGE_C, "-o", obj_path],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"{cc} -c -Wall -Wextra -Werror failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
                )

    def test_c_unit_harness_lifecycle_framing_and_sigpipe(self):
        cc = shutil.which("gcc") or shutil.which("clang")
        self.assertIsNotNone(cc, "Expected gcc or clang to run C unit tests")

        with tempfile.TemporaryDirectory(prefix="adb_bridge_ctest_") as tmpdir:
            harness_c = os.path.join(tmpdir, "test_harness.c")
            harness_bin = os.path.join(tmpdir, "test_harness")
            with open(harness_c, "w", encoding="utf-8") as fh:
                fh.write(C_HARNESS_SOURCE)

            build = subprocess.run(
                [
                    cc,
                    "-std=c99",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-pthread",
                    f"-I{ADB_BRIDGE_DIR}",
                    harness_c,
                    "-o",
                    harness_bin,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"Failed to build C test harness:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}",
            )

            run = subprocess.run([harness_bin], capture_output=True, text=True, timeout=15)
            self.assertEqual(
                run.returncode,
                0,
                f"C test harness failed (rc={run.returncode}):\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}",
            )
            self.assertIn("ALL_C_TESTS_PASSED", run.stdout)


class TestAdbBridgeBinary(unittest.TestCase):
    def test_vendored_binary_is_arm64_pie_with_linker64_and_readiness_line(self):
        self.assertTrue(os.path.isfile(ADB_BRIDGE_BIN))
        with open(ADB_BRIDGE_BIN, "rb") as fh:
            data = fh.read()

        self.assertGreaterEqual(len(data), 64)
        self.assertEqual(data[:4], b"\x7fELF")
        self.assertEqual(data[4], 2, "Expected 64-bit ELF (ELFCLASS64)")
        self.assertEqual(data[5], 1, "Expected little-endian ELF (ELFDATA2LSB)")

        e_type, e_machine = struct.unpack_from("<HH", data, 16)
        self.assertEqual(e_type, 3, "Expected PIE executable (ET_DYN)")
        self.assertEqual(e_machine, 183, "Expected ARM64 (EM_AARCH64)")
        self.assertIn(b"/system/bin/linker64\x00", data)
        self.assertIn(b"Connection to Diag established", data)


class TestAdbPyHardening(unittest.TestCase):
    def _import_adb_module(self):
        stubs = _missing_qcsuper_dependency_stubs()
        saved = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "qcsuper" or name.startswith("qcsuper.")
        }
        for name in saved:
            sys.modules.pop(name, None)

        added_path = QCSUPER_SRC_DIR not in sys.path
        if added_path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        try:
            with mock.patch.dict(sys.modules, stubs):
                mod = importlib.import_module("qcsuper.inputs.adb")
                return mod
        finally:
            if added_path and QCSUPER_SRC_DIR in sys.path:
                sys.path.remove(QCSUPER_SRC_DIR)
            for name in list(sys.modules):
                if name == "qcsuper" or name.startswith("qcsuper."):
                    sys.modules.pop(name, None)
            sys.modules.update(saved)

    def test_relaunch_adb_bridge_passes_callable_partial_drop_privileges(self):
        adb_mod = self._import_adb_module()
        connector = adb_mod.AdbConnector.__new__(adb_mod.AdbConnector)
        connector._disposed = True
        connector.adb_exe = "adb"
        connector.adb_host = "127.0.0.1"
        connector.can_use_exec_out = True
        connector.su_command = "su -c '%s'"
        connector.adb_shell = mock.MagicMock(return_value="")

        fake_proc = mock.MagicMock()
        fake_proc.stdout = ["Connection to Diag established\n"]
        fake_sock = mock.MagicMock()

        captured = {}

        def _fake_popen(*args, **kwargs):
            captured["preexec_fn"] = kwargs.get("preexec_fn")
            return fake_proc

        with mock.patch.object(adb_mod, "run_safe") as mock_run_safe, \
             mock.patch.object(adb_mod, "Popen", side_effect=_fake_popen), \
             mock.patch.object(adb_mod, "socket", return_value=fake_sock), \
             mock.patch.object(adb_mod, "drop_privileges") as mock_drop:
            connector._relaunch_adb_bridge()
            mock_run_safe.assert_called_once()
            preexec = captured.get("preexec_fn")
            self.assertIsInstance(preexec, functools.partial)
            self.assertIs(preexec.func, mock_drop)
            self.assertEqual(preexec.args, (True,))

            # Executing preexec_fn directly must invoke drop_privileges(True)
            preexec()
            mock_drop.assert_called_once_with(True)

    def test_get_gps_location_preserves_negative_coordinates(self):
        adb_mod = self._import_adb_module()
        connector = adb_mod.AdbConnector.__new__(adb_mod.AdbConnector)
        connector._disposed = True
        connector.adb_exe = "adb"
        connector.can_use_exec_out = True

        cases = [
            ("Location[gps 37.774929,-122.419416 hAcc=10]", (37.774929, -122.419416)),
            ("Location[fused -33.868820,151.209290 hAcc=8]", (-33.868820, 151.209290)),
            ("Location[gps -23.550520,-46.633308 hAcc=5]", (-23.550520, -46.633308)),
            ("Location[gps 48.856614,2.352222 hAcc=12]", (48.856614, 2.352222)),
            ("No location available", (None, None)),
        ]

        for dumpsys_text, expected in cases:
            fake_result = mock.MagicMock()
            fake_result.stdout = dumpsys_text.encode("utf-8")
            with mock.patch.object(adb_mod, "run_safe", return_value=fake_result):
                lat, lng = connector.get_gps_location()
                self.assertEqual((lat, lng), expected, f"Failed for input: {dumpsys_text}")


if __name__ == "__main__":
    unittest.main()
