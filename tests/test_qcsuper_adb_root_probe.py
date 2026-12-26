"""Unit tests for QCSuper AdbConnector root probe fallback and adb_shell error handling."""

import importlib
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _missing_adb_dependency_stubs():
    """Return minimal optional dependency stubs when absent in the test env."""
    stubs = {}

    try:
        importlib.import_module("pycrate_core.utils")
        importlib.import_module("pycrate_asn1dir.RRC3G")
    except ImportError:
        pycrate_core = types.ModuleType("pycrate_core")
        pycrate_core_utils = types.ModuleType("pycrate_core.utils")
        pycrate_core_utils.pack_val = lambda *args, **kwargs: b""
        pycrate_core_utils.TYPE_UINT = 0

        class _DummyElem:
            def __getattr__(self, _name):
                return object()

        rrc3g = types.ModuleType("pycrate_asn1dir.RRC3G")
        rrc3g.ASN1Obj = type("ASN1Obj", (), {"_SILENT": True})
        rrc3g.InformationElements = _DummyElem()
        rrc3g.Class_definitions = _DummyElem()

        pycrate_asn1dir = types.ModuleType("pycrate_asn1dir")
        pycrate_asn1dir.RRC3G = rrc3g

        stubs["pycrate_core"] = pycrate_core
        stubs["pycrate_core.utils"] = pycrate_core_utils
        stubs["pycrate_asn1dir"] = pycrate_asn1dir
        stubs["pycrate_asn1dir.RRC3G"] = rrc3g

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_mod = types.ModuleType("crcmod")
        crcmod_mod.mkCrcFun = lambda *args, **kwargs: (lambda data: 0)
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

    return stubs


def _proc_result(stdout=b"", stderr=b"", returncode=0):
    return types.SimpleNamespace(
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
    )


class TestAdbConnectorRootProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_adb_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()
        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_bare_connector(self, can_use_exec_out=True):
        conn = self.adb_mod.AdbConnector.__new__(self.adb_mod.AdbConnector)
        conn._disposed = True
        conn.adb_exe = "adb"
        conn.su_command = "%s"
        conn.can_use_exec_out = can_use_exec_out
        conn.ADB_TIMEOUT = 10
        return conn

    def _init_connector_with_fake_adb(self, handler):
        calls = []

        def fake_run_safe(args, **kwargs):
            calls.append((list(args), kwargs))
            return handler(args, kwargs)

        with mock.patch.object(
            self.adb_mod, "run_safe", side_effect=fake_run_safe
        ), mock.patch.object(
            self.adb_mod.AdbConnector,
            "_check_for_usb_diag_interface",
            return_value=None,
        ), mock.patch.object(
            self.adb_mod.AdbConnector,
            "_relaunch_adb_bridge",
        ) as relaunch_mock, mock.patch.object(
            self.adb_mod, "error"
        ) as error_mock:
            conn = self.adb_mod.AdbConnector(adb_exe="adb")

        return conn, calls, relaunch_mock, error_mock

    def test_prewritable_diag_succeeds_without_invoking_su_or_adb_root(self):
        def handler(args, _kwargs):
            if args == ["adb", "exec-out", "id"]:
                return _proc_result(b"uid=2000(shell)\n", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_WRITEABLE=" in args[2]:
                self.assertNotIn("su -c id", args[2])
                return _proc_result(
                    b"DIAG_NOT_WRITEABLE=0\n"
                    b"DIAG_NOT_EXISTS=0\n"
                    b"DEV_NOT_READABLE=0\n"
                    b"FFS_DIAG_NOT_HERE=1\n",
                    returncode=0,
                )
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_EXISTS=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_EXISTS=0\nFFS_DIAG_NOT_HERE=1\n", returncode=0
                )
            if args[:2] == ["adb", "push"]:
                return _proc_result(b"1 file pushed.\n", returncode=0)
            raise AssertionError(f"Unexpected adb command: {args}")

        conn, calls, relaunch_mock, error_mock = self._init_connector_with_fake_adb(
            handler
        )

        self.assertEqual(conn.su_command, "%s")
        relaunch_mock.assert_called_once()
        error_mock.assert_not_called()
        for cmd, _ in calls:
            self.assertNotIn("root", cmd)
            if len(cmd) > 2:
                self.assertNotIn("su ", cmd[2])

    def test_missing_diag_exits_before_invoking_su(self):
        calls = []

        def handler(args, **_kwargs):
            calls.append(list(args))
            if args == ["adb", "exec-out", "id"]:
                return _proc_result(b"uid=2000(shell)\n", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_WRITEABLE=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_WRITEABLE=1\n"
                    b"DIAG_NOT_EXISTS=1\n"
                    b"DEV_NOT_READABLE=0\n"
                    b"FFS_DIAG_NOT_HERE=1\n",
                    returncode=0,
                )
            raise AssertionError(f"Unexpected adb command: {args}")

        with mock.patch.object(
            self.adb_mod, "run_safe", side_effect=handler
        ), mock.patch.object(
            self.adb_mod.AdbConnector,
            "_check_for_usb_diag_interface",
            return_value=None,
        ), mock.patch.object(self.adb_mod, "error") as error_mock:
            with self.assertRaises(SystemExit):
                self.adb_mod.AdbConnector(adb_exe="adb")

        error_mock.assert_called_once()
        self.assertIn("/dev/diag", error_mock.call_args[0][0])
        for cmd in calls:
            self.assertNotIn("root", cmd)
            if len(cmd) > 2:
                self.assertNotIn("su ", cmd[2])

    def test_su_c_id_failure_falls_back_to_su_0_0(self):
        def handler(args, _kwargs):
            if args == ["adb", "exec-out", "id"]:
                return _proc_result(b"uid=2000(shell)\n", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_WRITEABLE=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_WRITEABLE=1\n"
                    b"DIAG_NOT_EXISTS=0\n"
                    b"DEV_NOT_READABLE=0\n"
                    b"FFS_DIAG_NOT_HERE=1\n",
                    returncode=0,
                )
            if args == ["adb", "exec-out", "su -c id"]:
                return _proc_result(
                    b"/system/bin/sh: su: inaccessible or not found\n",
                    returncode=127,
                )
            if args == ["adb", "exec-out", "su 0,0 sh -c 'id'"]:
                return _proc_result(b"uid=0(root) gid=0(root)\n", returncode=0)
            if (
                args[:2] == ["adb", "exec-out"]
                and args[2].startswith("su 0,0 sh -c '")
                and "DIAG_NOT_EXISTS=" in args[2]
            ):
                return _proc_result(
                    b"DIAG_NOT_EXISTS=0\nFFS_DIAG_NOT_HERE=1\n", returncode=0
                )
            if args[:2] == ["adb", "push"]:
                return _proc_result(b"1 file pushed.\n", returncode=0)
            raise AssertionError(f"Unexpected adb command: {args}")

        conn, calls, relaunch_mock, error_mock = self._init_connector_with_fake_adb(
            handler
        )

        self.assertEqual(conn.su_command, "su 0,0 sh -c '%s'")
        relaunch_mock.assert_called_once()
        error_mock.assert_not_called()
        self.assertNotIn(["adb", "root"], [cmd for cmd, _ in calls])

    def test_su_failures_fall_back_to_adb_root_and_wait_for_device(self):
        def handler(args, _kwargs):
            if args == ["adb", "exec-out", "id"]:
                return _proc_result(b"uid=2000(shell)\n", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_WRITEABLE=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_WRITEABLE=1\n"
                    b"DIAG_NOT_EXISTS=0\n"
                    b"DEV_NOT_READABLE=0\n"
                    b"FFS_DIAG_NOT_HERE=1\n",
                    returncode=0,
                )
            if args == ["adb", "exec-out", "su -c id"]:
                return _proc_result(b"su: not found\n", returncode=127)
            if args == ["adb", "exec-out", "su 0,0 sh -c 'id'"]:
                return _proc_result(b"su: not found\n", returncode=127)
            if args == ["adb", "root"]:
                return _proc_result(b"restarting adbd as root\n", returncode=0)
            if args == ["adb", "wait-for-device"]:
                return _proc_result(b"", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_EXISTS=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_EXISTS=0\nFFS_DIAG_NOT_HERE=1\n", returncode=0
                )
            if args[:2] == ["adb", "push"]:
                return _proc_result(b"1 file pushed.\n", returncode=0)
            raise AssertionError(f"Unexpected adb command: {args}")

        conn, calls, relaunch_mock, error_mock = self._init_connector_with_fake_adb(
            handler
        )

        self.assertEqual(conn.su_command, "%s")
        relaunch_mock.assert_called_once()
        error_mock.assert_not_called()
        executed_cmds = [cmd for cmd, _ in calls]
        self.assertIn(["adb", "root"], executed_cmds)
        self.assertIn(["adb", "wait-for-device"], executed_cmds)
        self.assertLess(
            executed_cmds.index(["adb", "root"]),
            executed_cmds.index(["adb", "wait-for-device"]),
        )

    def test_su_stdout_containing_generic_error_text_does_not_abort_fallback(self):
        def handler(args, _kwargs):
            if args == ["adb", "exec-out", "id"]:
                return _proc_result(b"uid=2000(shell)\n", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_WRITEABLE=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_WRITEABLE=1\n"
                    b"DIAG_NOT_EXISTS=0\n"
                    b"DEV_NOT_READABLE=0\n"
                    b"FFS_DIAG_NOT_HERE=1\n",
                    returncode=0,
                )
            if args == ["adb", "exec-out", "su -c id"]:
                return _proc_result(
                    b"su: error connecting to daemon: permission denied\n",
                    returncode=1,
                )
            if args == ["adb", "exec-out", "su 0,0 sh -c 'id'"]:
                return _proc_result(
                    b"Cannot execute su due to policy error\n",
                    returncode=1,
                )
            if args == ["adb", "root"]:
                return _proc_result(b"adbd is already running as root\n", returncode=0)
            if args == ["adb", "wait-for-device"]:
                return _proc_result(b"", returncode=0)
            if args[:2] == ["adb", "exec-out"] and "DIAG_NOT_EXISTS=" in args[2]:
                return _proc_result(
                    b"DIAG_NOT_EXISTS=0\nFFS_DIAG_NOT_HERE=1\n", returncode=0
                )
            if args[:2] == ["adb", "push"]:
                return _proc_result(b"1 file pushed.\n", returncode=0)
            raise AssertionError(f"Unexpected adb command: {args}")

        conn, calls, relaunch_mock, error_mock = self._init_connector_with_fake_adb(
            handler
        )

        self.assertEqual(conn.su_command, "%s")
        relaunch_mock.assert_called_once()
        error_mock.assert_not_called()
        self.assertIn(["adb", "root"], [cmd for cmd, _ in calls])

    def test_failed_adb_root_exits_without_calling_wait_for_device(self):
        cases = [
            (
                "cannot_run_as_root_rc0",
                _proc_result(
                    b"adbd cannot run as root in production builds\n", returncode=0
                ),
            ),
            (
                "nonzero_returncode",
                _proc_result(b"adb: unable to connect for root\n", returncode=1),
            ),
            (
                "nonzero_empty_output",
                _proc_result(b"", returncode=1),
            ),
        ]

        for name, root_result in cases:
            with self.subTest(case=name):
                calls = []

                def handler(args, **_kwargs):
                    calls.append(list(args))
                    if args == ["adb", "exec-out", "id"]:
                        return _proc_result(b"uid=2000(shell)\n", returncode=0)
                    if (
                        args[:2] == ["adb", "exec-out"]
                        and "DIAG_NOT_WRITEABLE=" in args[2]
                    ):
                        return _proc_result(
                            b"DIAG_NOT_WRITEABLE=1\n"
                            b"DIAG_NOT_EXISTS=0\n"
                            b"DEV_NOT_READABLE=0\n"
                            b"FFS_DIAG_NOT_HERE=1\n",
                            returncode=0,
                        )
                    if args == ["adb", "exec-out", "su -c id"]:
                        return _proc_result(b"su: not found\n", returncode=127)
                    if args == ["adb", "exec-out", "su 0,0 sh -c 'id'"]:
                        return _proc_result(b"su: not found\n", returncode=127)
                    if args == ["adb", "root"]:
                        return root_result
                    raise AssertionError(f"Unexpected adb command: {args}")

                with mock.patch.object(
                    self.adb_mod, "run_safe", side_effect=handler
                ), mock.patch.object(
                    self.adb_mod.AdbConnector,
                    "_check_for_usb_diag_interface",
                    return_value=None,
                ), mock.patch.object(self.adb_mod, "error") as error_mock:
                    with self.assertRaises(SystemExit):
                        self.adb_mod.AdbConnector(adb_exe="adb")

                self.assertIn(["adb", "root"], calls)
                self.assertNotIn(["adb", "wait-for-device"], calls)
                self.assertTrue(error_mock.called)
                self.assertIn("Could not get root to adb", error_mock.call_args_list[0][0][0])

    def test_adb_shell_aborts_on_transport_errors_even_when_check_returncode_false(self):
        transport_cases = [
            ("device_not_found", b"error: device not found\n", 1, "USB debugging"),
            ("no_devices", b"error: no devices/emulators found\n", 1, "USB debugging"),
            (
                "confirmation_dialog",
                b"error: device unauthorized.\nPlease check the confirmation dialog on your device.\n",
                1,
                "confirmation dialog",
            ),
            ("line_starts_error_colon", b"error: closed\n", 1, "Could not connect"),
            (
                "line_starts_adb_error_colon",
                b"adb: error: failed to get feature set: device offline\n",
                1,
                "Could not connect",
            ),
        ]

        for name, stdout, rc, expected_msg in transport_cases:
            with self.subTest(case=name):
                conn = self._make_bare_connector(can_use_exec_out=True)
                with mock.patch.object(
                    self.adb_mod,
                    "run_safe",
                    return_value=_proc_result(stdout=stdout, returncode=rc),
                ), mock.patch.object(self.adb_mod, "error") as error_mock:
                    with self.assertRaises(SystemExit):
                        conn.adb_shell("su -c id", check_returncode=False)

                self.assertTrue(error_mock.called)
                all_errors = " ".join(c[0][0] for c in error_mock.call_args_list)
                self.assertIn(expected_msg, all_errors)

    def test_adb_shell_aborts_on_timeout_even_when_check_returncode_false(self):
        conn = self._make_bare_connector(can_use_exec_out=True)
        timeout_exc = subprocess.TimeoutExpired(
            cmd=["adb", "exec-out", "su -c id"], timeout=10
        )

        with mock.patch.object(
            self.adb_mod, "run_safe", side_effect=timeout_exc
        ), mock.patch.object(self.adb_mod, "error") as error_mock:
            with self.assertRaises(SystemExit):
                conn.adb_shell("su -c id", check_returncode=False)

        error_mock.assert_called_once()
        self.assertIn("timed out", error_mock.call_args[0][0])

    def test_adb_shell_strict_default_still_aborts_on_nonzero_returncode(self):
        conn = self._make_bare_connector(can_use_exec_out=True)
        with mock.patch.object(
            self.adb_mod,
            "run_safe",
            return_value=_proc_result(stdout=b"command failed\n", returncode=1),
        ), mock.patch.object(self.adb_mod, "error") as error_mock:
            with self.assertRaises(SystemExit):
                conn.adb_shell("chmod 755 /data/local/tmp/adb_bridge")

        self.assertEqual(error_mock.call_count, 2)
        self.assertIn("Could not connect", error_mock.call_args_list[0][0][0])


if __name__ == "__main__":
    unittest.main()
