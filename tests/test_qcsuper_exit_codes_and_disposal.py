"""Regression tests for QCSuper exit code propagation, message isolation, and idempotent disposal."""

import gc
import importlib
import io
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper")
QCSUPER_SRC_DIR = os.path.join(QCSUPER_DIR, "src")


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
    stubs = {}

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_mod = types.ModuleType("crcmod")

        def _mkCrcFun(poly, initCrc=0, rev=True, xorOut=0):
            def _crc(data):
                crc = 0xFFFF
                for b in data:
                    crc ^= b
                    for _ in range(8):
                        crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
                return crc ^ 0xFFFF

            return _crc

        crcmod_mod.mkCrcFun = _mkCrcFun
        stubs["crcmod"] = crcmod_mod

    try:
        importlib.import_module("usb.core")
        importlib.import_module("usb.util")
    except ImportError:
        usb_mod = types.ModuleType("usb")
        usb_core = types.ModuleType("usb.core")
        usb_util = types.ModuleType("usb.util")

        class _USBError(Exception):
            pass

        usb_core.USBError = _USBError
        usb_core.find = lambda *args, **kwargs: None
        usb_core.Device = object
        usb_core.Configuration = object
        usb_core.Interface = object
        usb_core.Endpoint = object

        usb_util.dispose_resources = lambda *args, **kwargs: None
        usb_util.find_descriptor = lambda *args, **kwargs: None
        usb_util.endpoint_direction = lambda *args, **kwargs: 0
        usb_util.ENDPOINT_IN = 0x80
        usb_util.ENDPOINT_OUT = 0x00

        usb_mod.core = usb_core
        usb_mod.util = usb_util
        stubs["usb"] = usb_mod
        stubs["usb.core"] = usb_core
        stubs["usb.util"] = usb_util

    try:
        importlib.import_module("serial")
    except ImportError:
        serial_mod = types.ModuleType("serial")
        serial_mod.Serial = object
        stubs["serial"] = serial_mod

    return stubs


_SITE_STUB_CODE = r"""
import sys, types

try:
    import crcmod
except ImportError:
    crcmod_mod = types.ModuleType("crcmod")
    def _mkCrcFun(poly, initCrc=0, rev=True, xorOut=0):
        def _crc(data):
            crc = 0xFFFF
            for b in data:
                crc ^= b
                for _ in range(8):
                    crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
            return crc ^ 0xFFFF
        return _crc
    crcmod_mod.mkCrcFun = _mkCrcFun
    sys.modules["crcmod"] = crcmod_mod

try:
    import usb.core, usb.util
except ImportError:
    usb_mod = types.ModuleType("usb")
    usb_core = types.ModuleType("usb.core")
    usb_util = types.ModuleType("usb.util")
    class _USBError(Exception):
        pass
    usb_core.USBError = _USBError
    usb_core.find = lambda *a, **k: None
    usb_core.Device = object
    usb_core.Configuration = object
    usb_core.Interface = object
    usb_core.Endpoint = object
    usb_util.dispose_resources = lambda *a, **k: None
    usb_util.find_descriptor = lambda *a, **k: None
    usb_util.endpoint_direction = lambda *a, **k: 0
    usb_util.ENDPOINT_IN = 0x80
    usb_util.ENDPOINT_OUT = 0x00
    usb_mod.core = usb_core
    usb_mod.util = usb_util
    sys.modules["usb"] = usb_mod
    sys.modules["usb.core"] = usb_core
    sys.modules["usb.util"] = usb_util

try:
    import serial
except ImportError:
    serial_mod = types.ModuleType("serial")
    serial_mod.Serial = object
    sys.modules["serial"] = serial_mod
"""


class TestQCSuperExitCodesAndDisposal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
        cls.pyserial_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyserial")
        cls.pyusb_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyusb")
        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")
        cls.adb_wsl2_mod = importlib.import_module("qcsuper.inputs.adb_wsl2")
        cls.main_mod = importlib.import_module("qcsuper.main")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="qcsuper_exit_disposal_")
        with open(os.path.join(self.tmpdir, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write(_SITE_STUB_CODE)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_cli_subprocess(self, mode, cli_args):
        env = os.environ.copy()
        if mode == "script":
            env["PYTHONPATH"] = self.tmpdir
            cmd = [sys.executable, os.path.join(QCSUPER_DIR, "qcsuper.py")] + cli_args
        elif mode == "module":
            env["PYTHONPATH"] = os.pathsep.join([self.tmpdir, QCSUPER_SRC_DIR])
            cmd = [sys.executable, "-m", "qcsuper"] + cli_args
        else:
            raise ValueError(mode)
        return subprocess.run(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )

    def test_entry_points_exit_1_on_invalid_args_and_unreachable_socket(self):
        missing_sock = os.path.join(self.tmpdir, "missing.sock")
        empty_dlf = os.path.join(self.tmpdir, "empty.dlf")
        with open(empty_dlf, "wb"):
            pass

        cases = [
            ["--usb-modem", "invalid_format", "--info"],
            ["--adb-wsl2", os.path.join(self.tmpdir, "no_such_adb.exe"), "--info"],
            ["--dlf-read", empty_dlf],
            ["--dlf-read", empty_dlf, "--cli", "--info"],
            ["--tcp", "unix:"],
            ["--tcp", "unix:" + missing_sock, "--info"],
        ]
        for mode in ("script", "module"):
            for cli_args in cases:
                with self.subTest(mode=mode, cli_args=cli_args):
                    res = self._run_cli_subprocess(mode, cli_args)
                    self.assertEqual(
                        res.returncode,
                        1,
                        f"{mode} {cli_args} returned {res.returncode}, stderr={res.stderr.decode(errors='replace')}",
                    )

    def test_entry_points_exit_1_on_diag_timeout_over_unix_socket(self):
        sock_path = os.path.join(self.tmpdir, "silent.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        srv.settimeout(5.0)
        self.addCleanup(srv.close)

        accepted = []

        def _accept_and_hold():
            try:
                conn, _ = srv.accept()
                accepted.append(conn)
                time.sleep(2.0)
            except OSError:
                pass
            finally:
                for c in accepted:
                    try:
                        c.close()
                    except OSError:
                        pass

        t = threading.Thread(target=_accept_and_hold, daemon=True)
        t.start()

        # Patch BaseInput defaults via sitecustomize so the real CLI exits promptly.
        fast_timeout_stub = _SITE_STUB_CODE + (
            "\nimport qcsuper.inputs._base_input as _bi\n"
            "_orig_init = _bi.BaseInput.__init__\n"
            "def _fast_init(self):\n"
            "    _orig_init(self)\n"
            "    self.DIAG_TIMEOUT = 0.05\n"
            "    self.DIAG_MAX_RETRANSMITS = 0\n"
            "    self.DEINIT_TIMEOUT = 0.1\n"
            "_bi.BaseInput.__init__ = _fast_init\n"
        )
        with open(os.path.join(self.tmpdir, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write(fast_timeout_stub)

        res = self._run_cli_subprocess("module", ["--tcp", "unix:" + sock_path, "--info"])
        t.join(timeout=3.0)
        self.assertEqual(
            res.returncode,
            1,
            f"Expected exit 1 on DIAG timeout, got {res.returncode}; stderr={res.stderr.decode(errors='replace')}",
        )

    def test_send_recv_timeout_unmatched_and_error_set_exit_code_1(self):
        BaseInput = self.base_input_mod.BaseInput
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F
        DIAG_BAD_CMD_F = self.messages_mod.DIAG_BAD_CMD_F

        class _StubDiagInput(BaseInput):
            def __init__(self, reply_for_verno=None):
                super().__init__()
                self.DIAG_TIMEOUT = 0.05
                self.DIAG_MAX_RETRANSMITS = 0
                self.DEINIT_TIMEOUT = 0.05
                self._reply_for_verno = reply_for_verno
                self.stop_read = threading.Event()

            def send_request(self, opcode, payload):
                if opcode == DIAG_VERNO_F:
                    reply = self._reply_for_verno
                else:
                    # Echo opcode for init disable commands so we reach _QueryModule.on_init()
                    reply = bytes([opcode]) + b"\x00" * 8
                if reply is not None:
                    threading.Timer(
                        0.01, self.dispatch_diag_response, args=(reply,)
                    ).start()

            def read_loop(self):
                self.stop_read.wait(timeout=2.0)

        class _QueryModule:
            def __init__(self, inp):
                self.inp = inp

            def on_init(self):
                self.inp.send_recv(DIAG_VERNO_F, b"")

        # 1) Timeout
        inp_timeout = _StubDiagInput(reply_for_verno=None)
        inp_timeout.add_module(_QueryModule(inp_timeout))
        with mock.patch.object(self.base_input_mod, "error") as mock_err:
            rc = inp_timeout.run()
        inp_timeout.stop_read.set()
        self.assertEqual(rc, 1)
        self.assertEqual(inp_timeout.exit_code, 1)
        self.assertTrue(
            any("timed out" in str(c.args[0]) for c in mock_err.call_args_list),
            f"Expected timeout error log, got {mock_err.call_args_list}",
        )

        # 2a) Unmatched response opcode dropped by request-correlated dispatch_diag_response -> times out with exit 1
        inp_unmatched = _StubDiagInput(reply_for_verno=bytes([0xFE]) + b"\x00")
        inp_unmatched.add_module(_QueryModule(inp_unmatched))
        with mock.patch.object(self.base_input_mod, "warning") as mock_warn, mock.patch.object(
            self.base_input_mod, "error"
        ) as mock_err:
            rc = inp_unmatched.run()
        inp_unmatched.stop_read.set()
        self.assertEqual(rc, 1)
        self.assertEqual(inp_unmatched.exit_code, 1)
        self.assertTrue(
            any("Dropping mismatched Diag response" in str(c.args[0]) for c in mock_warn.call_args_list),
            f"Expected mismatched response warning log, got {mock_warn.call_args_list}",
        )
        self.assertTrue(
            any("timed out" in str(c.args[0]) for c in mock_err.call_args_list),
            f"Expected timeout error log after dropping mismatched reply, got {mock_err.call_args_list}",
        )

        # 2b) Defensive unmatched-response branch inside send_recv() still sets exit_code=1
        class _BypassMatcherDiagInput(_StubDiagInput):
            def send_request(self, opcode, payload):
                if opcode == DIAG_VERNO_F:
                    def _inject_unmatched():
                        with self.event_diag_response_received:
                            self.raw_diag_response = bytes([0xFE]) + b"\x00"
                            self._response_ready = True
                            self.event_diag_response_received.notify_all()
                    threading.Timer(0.01, _inject_unmatched).start()
                else:
                    super().send_request(opcode, payload)

        inp_unmatched_direct = _BypassMatcherDiagInput()
        inp_unmatched_direct.add_module(_QueryModule(inp_unmatched_direct))
        with mock.patch.object(self.base_input_mod, "error") as mock_err:
            rc = inp_unmatched_direct.run()
        inp_unmatched_direct.stop_read.set()
        self.assertEqual(rc, 1)
        self.assertEqual(inp_unmatched_direct.exit_code, 1)
        self.assertTrue(
            any("unmatched response" in str(c.args[0]) for c in mock_err.call_args_list),
            f"Expected unmatched response error log, got {mock_err.call_args_list}",
        )

        # 3) Error response opcode (accept_error=False)
        inp_error = _StubDiagInput(reply_for_verno=bytes([DIAG_BAD_CMD_F]) + b"\x00")
        inp_error.add_module(_QueryModule(inp_error))
        with mock.patch.object(self.base_input_mod, "error") as mock_err:
            rc = inp_error.run()
        inp_error.stop_read.set()
        self.assertEqual(rc, 1)
        self.assertEqual(inp_error.exit_code, 1)
        self.assertTrue(
            any("error response received" in str(c.args[0]) for c in mock_err.call_args_list),
            f"Expected error response log, got {mock_err.call_args_list}",
        )

    def test_read_thread_unhandled_exception_returns_exit_code_1(self):
        BaseInput = self.base_input_mod.BaseInput

        class _CrashingInput(BaseInput):
            def read_loop(self):
                raise RuntimeError("boom in read_loop")

        inp = _CrashingInput()
        inp.add_module(types.SimpleNamespace())
        rc = inp.run()
        self.assertEqual(rc, 1)
        self.assertEqual(inp.exit_code, 1)

    def test_pyserial_and_pyusb_read_loop_abort_returns_exit_code_1(self):
        # PySerial link loss in BaseInput.run()
        pyserial_conn = object.__new__(self.pyserial_mod.UsbModemPyserialConnector)
        self.base_input_mod.BaseInput.__init__(pyserial_conn)
        pyserial_conn._disposed = False
        pyserial_conn.device = "/dev/ttyUSB0"
        pyserial_conn.serial = types.SimpleNamespace(
            read=lambda size=1: b"", close=lambda: None
        )
        pyserial_conn.received_first_packet = False
        pyserial_conn._init_modules = lambda: None
        pyserial_conn.add_module(types.SimpleNamespace())

        with mock.patch.object(self.pyserial_mod, "error") as mock_ser_err:
            rc = pyserial_conn.run()
        self.assertEqual(rc, 1)
        self.assertEqual(pyserial_conn.exit_code, 1)
        mock_ser_err.assert_called_once()

        # PyUSB link loss after retries in BaseInput.run()
        pyusb_conn = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        self.base_input_mod.BaseInput.__init__(pyusb_conn)
        pyusb_conn._disposed = False
        pyusb_conn.dev_intf = types.SimpleNamespace(
            device=None,
            read_endpoint=types.SimpleNamespace(
                wMaxPacketSize=0x200,
                read=mock.Mock(side_effect=OSError("usb gone")),
            ),
        )
        pyusb_conn.received_first_packet = False
        pyusb_conn._init_modules = lambda: None
        pyusb_conn.add_module(types.SimpleNamespace())

        with (
            mock.patch.object(self.pyusb_mod, "sleep"),
            mock.patch.object(self.pyusb_mod, "error") as mock_usb_err,
        ):
            rc = pyusb_conn.run()
        self.assertEqual(rc, 1)
        self.assertEqual(pyusb_conn.exit_code, 1)
        mock_usb_err.assert_called_once()

    def test_dispatch_diag_message_isolates_failing_module_and_keeps_capture_alive(self):
        BaseInput = self.base_input_mod.BaseInput
        DIAG_MSG_F = self.messages_mod.DIAG_MSG_F

        received_good = []

        class _BadMsgModule:
            def on_message(self, opcode, payload):
                raise ValueError("bad message handler")

        class _GoodMsgModule:
            def on_message(self, opcode, payload):
                received_good.append((opcode, payload))

        class _MsgInput(BaseInput):
            def read_loop(self):
                self.dispatch_received_diag_packet(bytes([DIAG_MSG_F]) + b"hello")
                self.dispatch_received_diag_packet(bytes([DIAG_MSG_F]) + b"world")

        inp = _MsgInput()
        inp.add_module(_BadMsgModule())
        inp.add_module(_GoodMsgModule())

        with mock.patch.object(self.base_input_mod, "error") as mock_error:
            rc = inp.run()

        self.assertEqual(rc, 0)
        self.assertEqual(
            received_good,
            [(DIAG_MSG_F, b"hello"), (DIAG_MSG_F, b"world")],
        )
        self.assertEqual(mock_error.call_count, 2)
        self.assertIn("_BadMsgModule.on_message", mock_error.call_args_list[0][0][0])

    def test_base_input_run_gates_stty_on_tty_stdin_and_does_not_call_del(self):
        BaseInput = self.base_input_mod.BaseInput

        class _SimpleInput(BaseInput):
            def __init__(self):
                super().__init__()
                self.del_calls = 0

            def read_loop(self):
                return

            def __del__(self):
                self.del_calls += 1

        # Non-TTY stdin must not invoke stty and run() must not invoke __del__
        inp = _SimpleInput()
        inp.add_module(types.SimpleNamespace())
        non_tty = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", non_tty),
            mock.patch.object(self.base_input_mod, "which", return_value="/usr/bin/stty"),
            mock.patch.object(self.base_input_mod, "run") as mock_run,
        ):
            rc = inp.run()

        self.assertEqual(rc, 0)
        mock_run.assert_not_called()
        self.assertEqual(inp.del_calls, 0)

        # TTY stdin invokes stty sane once
        inp_tty = _SimpleInput()
        inp_tty.add_module(types.SimpleNamespace())
        fake_tty = types.SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(sys, "stdin", fake_tty),
            mock.patch.object(self.base_input_mod, "which", return_value="/usr/bin/stty"),
            mock.patch.object(self.base_input_mod, "run") as mock_run,
        ):
            rc = inp_tty.run()

        self.assertEqual(rc, 0)
        mock_run.assert_called_once_with(["stty", "sane"])
        self.assertEqual(inp_tty.del_calls, 0)

    def test_pyserial_dispose_idempotent_closes_serial_and_cleans_udev_once(self):
        fake_serial = mock.Mock()
        udev_file = os.path.join(self.tmpdir, "99-qcsuper-blacklist-ttyUSB0.rules")
        with open(udev_file, "w", encoding="utf-8") as f:
            f.write('KERNEL=="ttyUSB0", ENV{ID_MM_PORT_IGNORE}="1"\n')

        conn = object.__new__(self.pyserial_mod.UsbModemPyserialConnector)
        conn._disposed = False
        conn.device = "/dev/ttyUSB0"
        conn.serial = fake_serial
        conn.udev_rule_file_path = udev_file

        with (
            mock.patch.object(
                self.pyserial_mod,
                "run",
                return_value=types.SimpleNamespace(returncode=1),
            ) as mock_run,
            mock.patch.object(self.pyserial_mod, "Popen") as mock_popen,
        ):
            conn.dispose()
            self.assertIsNone(conn.serial)
            self.assertFalse(os.path.exists(udev_file))
            conn.dispose()
            del conn
            gc.collect()

        fake_serial.close.assert_called_once_with()
        self.assertEqual(mock_run.call_count, 3)
        mock_popen.assert_not_called()

    def test_tcp_connector_dispose_idempotent_and_connect_failure_closes_socket(self):
        fake_sock = mock.Mock()
        conn = object.__new__(self.tcp_mod.TcpConnector)
        conn._disposed = False
        conn.socket = fake_sock

        conn.dispose()
        self.assertIsNone(conn.socket)
        conn.dispose()
        del conn
        gc.collect()

        fake_sock.close.assert_called_once_with()

        # Connect failure closes socket before sys.exit(1)
        failing_sock = mock.Mock()
        failing_sock.connect.side_effect = ConnectionRefusedError("refused")
        with (
            mock.patch.object(self.tcp_mod, "socket", return_value=failing_sock),
            mock.patch.object(self.tcp_mod, "error"),
        ):
            with self.assertRaises(SystemExit) as cm:
                self.tcp_mod.TcpConnector("127.0.0.1:1")
        self.assertEqual(cm.exception.code, 1)
        failing_sock.close.assert_called_once_with()

    def test_pyusb_connector_dispose_idempotent(self):
        fake_device = object()
        conn = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        conn._disposed = False
        conn.dev_intf = types.SimpleNamespace(device=fake_device)

        with mock.patch.object(self.pyusb_mod, "dispose_resources") as mock_dispose:
            conn.dispose()
            self.assertIsNone(conn.dev_intf)
            conn.dispose()
            del conn
            gc.collect()

        mock_dispose.assert_called_once_with(fake_device)

    def test_adb_connector_dispose_closes_socket_and_reaps_child_with_no_zombie(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        pid = proc.pid
        fake_sock = mock.Mock()

        conn = object.__new__(self.adb_mod.AdbConnector)
        conn._disposed = False
        conn.socket = fake_sock
        conn.adb_proc = proc

        conn.dispose()
        self.assertIsNone(conn.socket)
        self.assertIsNone(conn.adb_proc)
        conn.dispose()
        del conn
        gc.collect()

        fake_sock.close.assert_called_once_with()
        self.assertIsNotNone(proc.returncode)
        # Child must already be reaped (no zombie left in process table).
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_adb_connector_kill_fallback_and_connect_failure_cleanup(self):
        # 1) TimeoutExpired triggers kill() + second wait()
        stub_proc = mock.Mock()
        stub_proc.poll.return_value = None
        stub_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd=["adb"], timeout=2.0),
            -9,
        ]
        stub_proc.stdout = mock.Mock()
        fake_sock = mock.Mock()

        conn = object.__new__(self.adb_mod.AdbConnector)
        conn._disposed = False
        conn.socket = fake_sock
        conn.adb_proc = stub_proc

        conn.dispose()
        stub_proc.terminate.assert_called_once_with()
        stub_proc.kill.assert_called_once_with()
        self.assertEqual(stub_proc.wait.call_count, 2)
        stub_proc.stdout.close.assert_called_once_with()
        fake_sock.close.assert_called_once_with()

        # 2) _relaunch_adb_bridge connect failure closes socket and reaps adb_proc
        bridge_proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time; print('Connection to Diag established', flush=True); time.sleep(60)",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
        )
        bridge_pid = bridge_proc.pid
        failing_sock = mock.Mock()
        failing_sock.connect.side_effect = ConnectionRefusedError("refused")

        conn2 = object.__new__(self.adb_mod.AdbConnector)
        conn2._disposed = False
        conn2.adb_exe = "adb"
        conn2.adb_host = "127.0.0.1"
        conn2.can_use_exec_out = True
        conn2.su_command = "%s"
        conn2.socket = None
        conn2.adb_proc = None
        conn2.adb_shell = mock.Mock(return_value="")

        with (
            mock.patch.object(self.adb_mod, "run_safe"),
            mock.patch.object(self.adb_mod, "Popen", return_value=bridge_proc),
            mock.patch.object(self.adb_mod, "socket", return_value=failing_sock),
            mock.patch.object(self.adb_mod, "error"),
        ):
            with self.assertRaises(SystemExit) as cm:
                conn2._relaunch_adb_bridge()

        self.assertEqual(cm.exception.code, 1)
        self.assertIsNone(conn2.socket)
        self.assertIsNone(conn2.adb_proc)
        failing_sock.close.assert_called_once_with()
        self.assertIsNotNone(bridge_proc.returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(bridge_pid, os.WNOHANG)

    def test_adb_wsl2_connector_gc_and_del_invoke_own_dispose_not_inner_del(self):
        inner_del_calls = []

        class _InnerConnector:
            def __init__(self):
                self.dispose_calls = 0

            def dispose(self, disposing=True):
                self.dispose_calls += 1

            def __del__(self):
                inner_del_calls.append(True)

        # Case 1: Garbage collection invokes AdbWsl2Connector.dispose(disposing=False)
        inner = _InnerConnector()
        down_calls = []
        wrapper = object.__new__(self.adb_wsl2_mod.AdbWsl2Connector)
        wrapper._disposed = False
        wrapper._connector = inner
        wrapper._win_bridge_ctr_path = r"\\wsl$\Ubuntu\bridge.ps1"
        wrapper._wsl_distro_name = "Ubuntu"

        with mock.patch.object(
            self.adb_wsl2_mod.AdbWsl2Connector,
            "_down",
            side_effect=lambda: (down_calls.append(True) or 0),
        ):
            # Explicit attribute lookup of __del__ must resolve to wrapper's own __del__
            self.assertIs(wrapper.__del__.__self__, wrapper)
            del wrapper
            gc.collect()

        self.assertEqual(inner.dispose_calls, 1)
        self.assertEqual(len(down_calls), 1)
        # Inner connector is still referenced here, so its __del__ was NOT proxied.
        self.assertEqual(inner_del_calls, [])

        # Case 2: Calling dispose() twice followed by GC runs teardown once
        inner2 = _InnerConnector()
        down_calls_2 = []
        wrapper2 = object.__new__(self.adb_wsl2_mod.AdbWsl2Connector)
        wrapper2._disposed = False
        wrapper2._connector = inner2
        wrapper2._win_bridge_ctr_path = r"\\wsl$\Ubuntu\bridge.ps1"
        wrapper2._wsl_distro_name = "Ubuntu"

        with mock.patch.object(
            self.adb_wsl2_mod.AdbWsl2Connector,
            "_down",
            side_effect=lambda: (down_calls_2.append(True) or 0),
        ):
            wrapper2.dispose()
            wrapper2.dispose()
            del wrapper2
            gc.collect()

        self.assertEqual(inner2.dispose_calls, 1)
        self.assertEqual(len(down_calls_2), 1)

    def test_main_propagates_int_exit_code_and_defaults_non_int_run_return_to_zero(self):
        for run_return, expected_rc in (
            (0, 0),
            (1, 1),
            (None, 0),
            (mock.MagicMock(), 0),
        ):
            with self.subTest(run_return=type(run_return).__name__):
                fake_input = mock.MagicMock()
                fake_input.modules = []
                fake_input.add_module.side_effect = fake_input.modules.append
                fake_input.run.return_value = run_return

                with (
                    mock.patch.object(
                        self.main_mod, "TcpConnector", return_value=fake_input
                    ),
                    mock.patch.object(
                        sys,
                        "argv",
                        ["qcsuper.py", "--tcp", "127.0.0.1:9999", "--info"],
                    ),
                ):
                    rc = self.main_mod.main()

                self.assertEqual(rc, expected_rc)
                fake_input.run.assert_called_once_with()
                fake_input.dispose.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
