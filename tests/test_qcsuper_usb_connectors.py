"""Regression tests for QCSuper USB connectors (pyusb and pyserial)."""

import importlib
import logging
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


class _StopLoop(BaseException):
    """Sentinel BaseException (not caught by except Exception) to end read_loop."""


class _FakeReadEndpoint:
    def __init__(self, responses, max_packet_size=0x200):
        self._responses = iter(responses)
        self.wMaxPacketSize = max_packet_size

    def read(self, size, timeout=0):
        item = next(self._responses)
        if isinstance(item, BaseException):
            raise item
        return item


class _FakeSerial:
    def __init__(self, chunks):
        self._chunks = iter(chunks)

    def read(self, size=1):
        try:
            item = next(self._chunks)
        except StopIteration:
            return b""
        if isinstance(item, BaseException):
            raise item
        return item


class _CapturingHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []
        self.formatted_messages = []

    def emit(self, record):
        self.records.append(record)
        self.formatted_messages.append(record.getMessage())


class TestQCSuperUsbConnectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.pyusb_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyusb")
        cls.pyserial_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyserial")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_pyusb_connector(self, read_responses):
        connector = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        connector.dev_intf = types.SimpleNamespace(
            device=None,
            read_endpoint=_FakeReadEndpoint(read_responses),
        )
        connector.received_first_packet = False
        dispatched = []
        connector.dispatch_received_diag_packet = dispatched.append
        return connector, dispatched

    def _make_pyserial_connector(self, serial_chunks=()):
        connector = object.__new__(self.pyserial_mod.UsbModemPyserialConnector)
        connector.device = "/dev/ttyUSB2"
        connector.serial = _FakeSerial(serial_chunks)
        connector.received_first_packet = False
        dispatched = []
        connector.dispatch_received_diag_packet = dispatched.append
        return connector, dispatched

    def test_pyusb_first_read_error_retries_without_unbound_local(self):
        payload = b"\x00\x11\x22\x33"
        connector, dispatched = self._make_pyusb_connector([])
        framed = connector.hdlc_encapsulate(payload)
        connector.dev_intf.read_endpoint = _FakeReadEndpoint(
            [
                OSError("transient usb timeout"),
                framed,
                _StopLoop(),
            ]
        )

        with mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep:
            with self.assertRaises(_StopLoop):
                connector.read_loop()

        mock_sleep.assert_called_once_with(2)
        self.assertEqual(dispatched, [payload])

    def test_pyusb_post_frame_read_error_does_not_replay_stale_bytes(self):
        payload_1 = b"\x00\x01\x02\x03"
        payload_2 = b"\x00\x04\x05\x06"
        connector, dispatched = self._make_pyusb_connector([])
        framed_1 = connector.hdlc_encapsulate(payload_1)
        framed_2 = connector.hdlc_encapsulate(payload_2)
        connector.dev_intf.read_endpoint = _FakeReadEndpoint(
            [
                framed_1,
                OSError("transient usb glitch"),
                framed_2,
                _StopLoop(),
            ]
        )

        with mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep:
            with self.assertRaises(_StopLoop):
                connector.read_loop()

        mock_sleep.assert_called_once_with(2)
        self.assertEqual(dispatched, [payload_1, payload_2])

    def test_pyusb_retry_resets_after_success_and_exits_after_four_consecutive_errors(
        self,
    ):
        payload = b"\x00\xaa\xbb"
        connector, dispatched = self._make_pyusb_connector([])
        framed = connector.hdlc_encapsulate(payload)
        connector.dev_intf.read_endpoint = _FakeReadEndpoint(
            [
                OSError("err 1"),
                OSError("err 2"),
                framed,
                OSError("err 3"),
                OSError("err 4"),
                OSError("err 5"),
                OSError("err 6"),
            ]
        )

        with (
            mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep,
            mock.patch.object(self.pyusb_mod, "error") as mock_error,
        ):
            with self.assertRaises(SystemExit):
                connector.read_loop()

        # 2 retries before reset + 3 retries before 4th consecutive error exits.
        self.assertEqual(mock_sleep.call_count, 5)
        self.assertEqual(dispatched, [payload])
        mock_error.assert_called_once_with(
            "Connection to the USB link lost despite retries"
        )

    def test_pyserial_handle_modemmanager_non_root_logs_error_and_exits(self):
        connector, _ = self._make_pyserial_connector()
        connector._try_escalate = mock.Mock()

        with (
            mock.patch.object(self.pyserial_mod, "which", return_value="/usr/bin/tool"),
            mock.patch.object(
                self.pyserial_mod,
                "makedirs",
                side_effect=PermissionError("permission denied"),
            ),
            mock.patch.object(self.pyserial_mod, "geteuid", return_value=1000),
            mock.patch.object(self.pyserial_mod, "error") as mock_error,
        ):
            with self.assertRaises(SystemExit):
                connector.handle_modemmanager_interference()

        connector._try_escalate.assert_called_once_with()
        mock_error.assert_called_once()
        self.assertIn("ModemManager is running", mock_error.call_args[0][0])

    def test_pyserial_handle_modemmanager_root_formats_warning_with_exception(self):
        connector, _ = self._make_pyserial_connector()
        handler = _CapturingHandler()
        root_logger = logging.getLogger()
        orig_level = root_logger.level
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.WARNING)
        self.addCleanup(root_logger.removeHandler, handler)
        self.addCleanup(root_logger.setLevel, orig_level)

        err = subprocess.CalledProcessError(1, ["udevadm", "control", "--reload-rules"])

        with (
            mock.patch.object(self.pyserial_mod, "which", return_value="/usr/bin/tool"),
            mock.patch.object(self.pyserial_mod, "makedirs", side_effect=err),
            mock.patch.object(self.pyserial_mod, "geteuid", return_value=0),
        ):
            connector.handle_modemmanager_interference()

        self.assertEqual(len(handler.formatted_messages), 1)
        self.assertIn(
            "Cannot dynamically create an udev rule for preventing ModemManager to access the Diag port:",
            handler.formatted_messages[0],
        )
        self.assertIn("udevadm", handler.formatted_messages[0])

    def test_pyserial_read_loop_warns_and_continues_on_empty_hdlc_frame_then_exits_on_eof(
        self,
    ):
        payload = b"\x00\xde\xad\xbe\xef"
        connector, dispatched = self._make_pyserial_connector()
        framed = connector.hdlc_encapsulate(payload)
        # Lone 0x7e trailer byte, another lone 0x7e, then valid frame byte-by-byte, then EOF b''.
        chunks = [b"\x7e", b"\x7e"] + [bytes([b]) for b in framed] + [b""]
        connector.serial = _FakeSerial(chunks)

        with (
            mock.patch.object(self.pyserial_mod, "warning") as mock_warning,
            mock.patch.object(self.pyserial_mod, "error") as mock_error,
        ):
            with self.assertRaises(SystemExit):
                connector.read_loop()

        self.assertEqual(dispatched, [payload])
        self.assertEqual(
            mock_warning.call_args_list,
            [
                mock.call("(Received an empty diag frame)"),
                mock.call("(Received an empty diag frame)"),
            ],
        )
        mock_error.assert_called_once_with(
            "\nThe serial port was closed or preempted by another process."
        )


if __name__ == "__main__":
    unittest.main()
