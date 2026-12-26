"""Regression tests for QCSuper AdbConnector USB probing and bridge launch."""

import functools
import importlib
import io
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
    stubs = {}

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


class TestAdbConnectorUsbProbingAndBridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")
        cls.devfinder_mod = importlib.import_module(
            "qcsuper.inputs.usb_modem_pyusb_devfinder"
        )

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_adb_connector(self):
        conn = self.adb_mod.AdbConnector.__new__(self.adb_mod.AdbConnector)
        conn._disposed = True
        conn.adb_exe = "adb"
        conn.adb_host = "localhost"
        conn.su_command = "%s"
        conn.can_use_exec_out = True
        conn.ADB_TIMEOUT = 10
        return conn

    def _fake_devices_result(self, text):
        return types.SimpleNamespace(
            stdout=text.encode("utf-8"),
            stderr=b"",
            returncode=0,
        )

    def test_getenv_imported_unconditionally(self):
        self.assertIs(self.adb_mod.getenv, os.getenv)

    def test_android_serial_matches_specific_usb_device(self):
        conn = self._make_adb_connector()
        devices_output = (
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "List of devices attached\n"
            "TABLET_SER   device usb:1-1 product:tab model:TB_X704V transport_id:1\n"
            "SCOUT_SER    device usb:2-4 product:phone model:Pixel transport_id:2\n"
            "\n"
        )
        fake_intf = types.SimpleNamespace(not_found_reason=None)

        with mock.patch.dict(os.environ, {"ANDROID_SERIAL": "SCOUT_SER"}, clear=False), \
             mock.patch.object(
                 self.adb_mod, "run_safe", return_value=self._fake_devices_result(devices_output)
             ), \
             mock.patch.object(self.adb_mod, "exists", return_value=True), \
             mock.patch.object(
                 self.adb_mod.PyusbDevInterface, "from_bus_port", return_value=fake_intf
             ) as from_bus_port_mock:
            result = conn._check_for_usb_diag_interface()

        self.assertIs(result, fake_intf)
        from_bus_port_mock.assert_called_once_with(2, 4)

    def test_wireless_tcp_target_returns_none_even_with_usb_tablet_attached(self):
        conn = self._make_adb_connector()
        devices_output = (
            "List of devices attached\n"
            "TABLET_SER          device usb:1-1 product:tab model:TB_X704V transport_id:1\n"
            "192.168.1.50:5555   device product:phone model:Pixel transport_id:2\n"
        )

        with mock.patch.dict(os.environ, {"ANDROID_SERIAL": "192.168.1.50:5555"}, clear=False), \
             mock.patch.object(
                 self.adb_mod, "run_safe", return_value=self._fake_devices_result(devices_output)
             ), \
             mock.patch.object(self.adb_mod, "exists", return_value=True), \
             mock.patch.object(
                 self.adb_mod.PyusbDevInterface, "from_bus_port"
             ) as from_bus_port_mock:
            result = conn._check_for_usb_diag_interface()

        self.assertIsNone(result)
        from_bus_port_mock.assert_not_called()

    def test_unauthorized_and_offline_devices_are_filtered_out(self):
        conn = self._make_adb_connector()
        devices_output = (
            "List of devices attached\n"
            "UNAUTH_SER   unauthorized usb:1-2 transport_id:1\n"
            "OFFLINE_SER  offline usb:1-3 transport_id:2\n"
        )

        for env_patch in ({"ANDROID_SERIAL": "UNAUTH_SER"}, {"ANDROID_SERIAL": ""}):
            with self.subTest(env=env_patch):
                with mock.patch.dict(os.environ, env_patch, clear=False), \
                     mock.patch.object(
                         self.adb_mod,
                         "run_safe",
                         return_value=self._fake_devices_result(devices_output),
                     ), \
                     mock.patch.object(self.adb_mod, "exists", return_value=True), \
                     mock.patch.object(
                         self.adb_mod.PyusbDevInterface, "from_bus_port"
                     ) as from_bus_port_mock:
                    result = conn._check_for_usb_diag_interface()

                self.assertIsNone(result)
                from_bus_port_mock.assert_not_called()

    def test_single_authorized_device_selected_alongside_unauthorized_when_serial_unset(self):
        conn = self._make_adb_connector()
        devices_output = (
            "List of devices attached\n"
            "UNAUTH_SER   unauthorized usb:1-1 transport_id:1\n"
            "AUTH_SER     device usb:1-5 product:tab model:TB_X704V transport_id:2\n"
        )
        fake_intf = types.SimpleNamespace(not_found_reason=None)

        env = dict(os.environ)
        env.pop("ANDROID_SERIAL", None)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 self.adb_mod, "run_safe", return_value=self._fake_devices_result(devices_output)
             ), \
             mock.patch.object(self.adb_mod, "exists", return_value=True), \
             mock.patch.object(
                 self.adb_mod.PyusbDevInterface, "from_bus_port", return_value=fake_intf
             ) as from_bus_port_mock:
            result = conn._check_for_usb_diag_interface()

        self.assertIs(result, fake_intf)
        from_bus_port_mock.assert_called_once_with(1, 5)

    def test_ambiguous_multi_device_without_android_serial_returns_none(self):
        conn = self._make_adb_connector()
        devices_output = (
            "List of devices attached\n"
            "DEV_A   device usb:1-1 product:a transport_id:1\n"
            "DEV_B   device usb:1-2 product:b transport_id:2\n"
        )

        env = dict(os.environ)
        env.pop("ANDROID_SERIAL", None)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 self.adb_mod, "run_safe", return_value=self._fake_devices_result(devices_output)
             ), \
             mock.patch.object(self.adb_mod, "exists", return_value=True), \
             mock.patch.object(
                 self.adb_mod.PyusbDevInterface, "from_bus_port"
             ) as from_bus_port_mock:
            result = conn._check_for_usb_diag_interface()

        self.assertIsNone(result)
        from_bus_port_mock.assert_not_called()

    def test_hub_port_chain_parsed_and_resolved_in_from_bus_port(self):
        conn = self._make_adb_connector()
        devices_output = (
            "List of devices attached\n"
            "HUB_DEV   device usb:1-1.2.3 product:phone model:Pixel transport_id:1\n"
        )
        fake_intf = types.SimpleNamespace(not_found_reason=None)

        with mock.patch.dict(os.environ, {"ANDROID_SERIAL": "HUB_DEV"}, clear=False), \
             mock.patch.object(
                 self.adb_mod, "run_safe", return_value=self._fake_devices_result(devices_output)
             ), \
             mock.patch.object(self.adb_mod, "exists", return_value=True), \
             mock.patch.object(
                 self.adb_mod.PyusbDevInterface, "from_bus_port", return_value=fake_intf
             ) as from_bus_port_mock:
            result = conn._check_for_usb_diag_interface()

        self.assertIs(result, fake_intf)
        from_bus_port_mock.assert_called_once_with(1, "1.2.3")

        # Verify PyusbDevInterface.from_bus_port accepts both int and hub port chain str.
        opened_paths = []

        def _fake_open(path, *args, **kwargs):
            opened_paths.append(path)
            if path.endswith("busnum"):
                return io.StringIO("1\n")
            if path.endswith("devnum"):
                return io.StringIO("7\n")
            raise FileNotFoundError(path)

        for port_arg, expected_prefix in (
            (2, "/sys/bus/usb/devices/1-2/"),
            ("1.2.3", "/sys/bus/usb/devices/1-1.2.3/"),
        ):
            opened_paths.clear()
            with mock.patch("builtins.open", side_effect=_fake_open), \
                 mock.patch.object(
                     self.devfinder_mod.PyusbDevInterface, "_find_by_bus_device"
                 ) as find_bus_mock, \
                 mock.patch.object(
                     self.devfinder_mod.PyusbDevInterface, "_find_endpoints"
                 ), \
                 mock.patch.object(
                     self.devfinder_mod.PyusbDevInterface, "_find_char_dev"
                 ):
                self.devfinder_mod.PyusbDevInterface.from_bus_port(1, port_arg)

            self.assertEqual(
                opened_paths,
                [expected_prefix + "busnum", expected_prefix + "devnum"],
            )
            find_bus_mock.assert_called_once_with(1, 7)

    def test_relaunch_adb_bridge_preexec_fn_invokes_drop_privileges_true(self):
        conn = self._make_adb_connector()
        fake_proc = types.SimpleNamespace(
            stdout=iter(["Connection to Diag established\n"]),
            terminate=mock.MagicMock(),
        )
        fake_socket = mock.MagicMock()
        drop_mock = mock.MagicMock()

        with mock.patch.object(conn, "adb_shell"), \
             mock.patch.object(self.adb_mod, "run_safe"), \
             mock.patch.object(self.adb_mod, "drop_privileges", drop_mock), \
             mock.patch.object(self.adb_mod, "Popen", return_value=fake_proc) as popen_mock, \
             mock.patch.object(self.adb_mod, "socket", return_value=fake_socket):
            conn._relaunch_adb_bridge()

        popen_mock.assert_called_once()
        preexec_fn = popen_mock.call_args.kwargs["preexec_fn"]
        self.assertIsInstance(preexec_fn, functools.partial)
        drop_mock.assert_not_called()

        ret = preexec_fn()
        self.assertNotIsInstance(ret, functools.partial)
        drop_mock.assert_called_once_with(True)

    def test_relaunch_adb_bridge_preserves_none_preexec_fn_when_non_unix(self):
        conn = self._make_adb_connector()
        fake_proc = types.SimpleNamespace(
            stdout=iter(["Connection to Diag established\n"]),
            terminate=mock.MagicMock(),
        )
        fake_socket = mock.MagicMock()

        with mock.patch.object(conn, "adb_shell"), \
             mock.patch.object(self.adb_mod, "run_safe"), \
             mock.patch.object(self.adb_mod, "drop_privileges", None), \
             mock.patch.object(self.adb_mod, "Popen", return_value=fake_proc) as popen_mock, \
             mock.patch.object(self.adb_mod, "socket", return_value=fake_socket):
            conn._relaunch_adb_bridge()

        popen_mock.assert_called_once()
        self.assertIsNone(popen_mock.call_args.kwargs["preexec_fn"])


if __name__ == "__main__":
    unittest.main()
