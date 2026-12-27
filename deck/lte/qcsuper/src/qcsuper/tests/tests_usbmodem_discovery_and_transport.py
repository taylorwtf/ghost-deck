#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
import importlib
import os
import sys
import tempfile
import threading
import types
from os.path import dirname, realpath
from unittest import TestCase, mock

TESTS_DIR = dirname(realpath(__file__))
MODULE_DIR = dirname(TESTS_DIR)
SRC_DIR = dirname(MODULE_DIR)

if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
    stubs = {}

    try:
        importlib.import_module('crcmod')
    except ImportError:
        crcmod_mod = types.ModuleType('crcmod')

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
        stubs['crcmod'] = crcmod_mod

    try:
        importlib.import_module('usb.core')
        importlib.import_module('usb.util')
    except ImportError:
        usb_mod = types.ModuleType('usb')
        usb_core = types.ModuleType('usb.core')
        usb_util = types.ModuleType('usb.util')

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
        usb_util.endpoint_direction = lambda addr: addr & 0x80
        usb_util.ENDPOINT_IN = 0x80
        usb_util.ENDPOINT_OUT = 0x00

        usb_mod.core = usb_core
        usb_mod.util = usb_util
        stubs['usb'] = usb_mod
        stubs['usb.core'] = usb_core
        stubs['usb.util'] = usb_util

    return stubs


class _FakeDevice:
    def __init__(self, cfgs):
        self._cfgs = list(cfgs)
        self.bus = 1
        self.address = 7

    def configurations(self):
        return list(self._cfgs)

    def __getitem__(self, idx):
        return self._cfgs[idx]


class UsbmodemDiscoveryAndTransportTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.devfinder_mod = importlib.import_module(
            'qcsuper.inputs.usb_modem_pyusb_devfinder'
        )
        cls.pyusb_mod = importlib.import_module(
            'qcsuper.inputs.usb_modem_pyusb'
        )
        cls.adb_mod = importlib.import_module('qcsuper.inputs.adb')
        cls.base_input_mod = importlib.import_module(
            'qcsuper.inputs._base_input'
        )
        cls.argparser_mod = importlib.import_module(
            'qcsuper.inputs.usb_modem_argparser'
        )

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()

    def test_find_cfg_intf_matches_secondary_configuration(self):
        cfg0 = types.SimpleNamespace(bConfigurationValue=1, name='cfg0')
        cfg1 = types.SimpleNamespace(bConfigurationValue=2, name='cfg1')
        diag_intf = types.SimpleNamespace(configuration=1, bInterfaceNumber=3)
        device = _FakeDevice([cfg0, cfg1])

        def fake_find_descriptor(cfg, **kwargs):
            if cfg is cfg1 and kwargs.get('bInterfaceProtocol') == 48:
                return diag_intf
            return None

        dev_intf = self.devfinder_mod.PyusbDevInterface()
        dev_intf.device = device

        with mock.patch.object(
            self.devfinder_mod,
            'find_descriptor',
            side_effect=fake_find_descriptor,
        ):
            dev_intf._find_cfg_intf()

        self.assertIsNone(dev_intf.not_found_reason)
        self.assertIs(dev_intf.interface, diag_intf)
        self.assertIs(dev_intf.configuration, cfg1)

    def test_find_auto_matches_secondary_configuration(self):
        cfg0 = types.SimpleNamespace(bConfigurationValue=1, name='cfg0')
        cfg1 = types.SimpleNamespace(bConfigurationValue=2, name='cfg1')
        diag_intf = types.SimpleNamespace(configuration=1, bInterfaceNumber=2)
        device = _FakeDevice([cfg0, cfg1])

        def fake_find_descriptor(cfg, **kwargs):
            if cfg is cfg1 and kwargs.get('bInterfaceProtocol') == 255:
                return diag_intf
            return None

        dev_intf = self.devfinder_mod.PyusbDevInterface()

        with (
            mock.patch.object(
                self.devfinder_mod, 'find', return_value=[device]
            ),
            mock.patch.object(
                self.devfinder_mod,
                'find_descriptor',
                side_effect=fake_find_descriptor,
            ),
        ):
            dev_intf._find_auto()

        self.assertIsNone(dev_intf.not_found_reason)
        self.assertIs(dev_intf.device, device)
        self.assertIs(dev_intf.interface, diag_intf)
        self.assertIs(dev_intf.configuration, cfg1)

    def test_adb_check_for_usb_diag_interface_resolves_full_hub_port_chain(
        self,
    ):
        connector = object.__new__(self.adb_mod.AdbConnector)
        connector._disposed = True
        connector.adb_exe = 'adb'

        adb_output = (
            b'List of devices attached\n'
            b'0123456789abcdef       device usb:1-1.2 product:foo model:bar\n'
        )
        fake_run_result = types.SimpleNamespace(stdout=adb_output, stderr=b'')

        opened_paths = []
        orig_open = open

        def fake_open(path, *args, **kwargs):
            opened_paths.append(path)
            raise FileNotFoundError(path)

        with (
            mock.patch.object(
                self.adb_mod, 'run_safe', return_value=fake_run_result
            ),
            mock.patch.object(self.adb_mod, 'exists', return_value=True),
            mock.patch('builtins.open', side_effect=fake_open),
        ):
            result = connector._check_for_usb_diag_interface()

        self.assertIsNone(result)
        self.assertIn('/sys/bus/usb/devices/1-1.2/busnum', opened_paths)

    def test_from_bus_port_accepts_hub_chain_and_handles_invalid_sysfs(self):
        # Missing sysfs path -> bus_device_not_found
        with mock.patch(
            'builtins.open', side_effect=FileNotFoundError('missing')
        ):
            dev_intf = self.devfinder_mod.PyusbDevInterface.from_bus_port(
                1, '1.2.3'
            )
        self.assertEqual(
            dev_intf.not_found_reason,
            self.devfinder_mod.PyusbDevNotFoundReason.bus_device_not_found,
        )

        # Non-integer busnum -> ValueError caught -> bus_device_not_found
        with mock.patch(
            'builtins.open', mock.mock_open(read_data='not_a_number\n')
        ):
            dev_intf = self.devfinder_mod.PyusbDevInterface.from_bus_port(
                1, '1.2'
            )
        self.assertEqual(
            dev_intf.not_found_reason,
            self.devfinder_mod.PyusbDevNotFoundReason.bus_device_not_found,
        )

        # Valid integer port_idx still works for backwards compatibility
        opened_paths = []

        def fake_open(path, *args, **kwargs):
            opened_paths.append(path)
            if path.endswith('busnum'):
                return mock.mock_open(read_data='1\n')()
            if path.endswith('devnum'):
                return mock.mock_open(read_data='9\n')()
            raise FileNotFoundError(path)

        with (
            mock.patch('builtins.open', side_effect=fake_open),
            mock.patch.object(self.devfinder_mod, 'find', return_value=None),
        ):
            dev_intf = self.devfinder_mod.PyusbDevInterface.from_bus_port(1, 2)
        self.assertEqual(
            opened_paths,
            [
                '/sys/bus/usb/devices/1-2/busnum',
                '/sys/bus/usb/devices/1-2/devnum',
            ],
        )
        self.assertEqual(
            dev_intf.not_found_reason,
            self.devfinder_mod.PyusbDevNotFoundReason.bus_device_not_found,
        )

    def test_sysbus_mount_finder_skips_transient_and_corrupt_sysfs_entries(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Valid device/interface
            valid_dev = os.path.join(tmpdir, '1-1')
            valid_intf = os.path.join(valid_dev, '1-1:1.0')
            valid_tty = os.path.join(valid_intf, 'ttyUSB0')
            os.makedirs(valid_tty)
            for fname, val in [
                ('idVendor', '05c6\n'),
                ('idProduct', '9008\n'),
                ('busnum', '1\n'),
                ('devnum', '5\n'),
            ]:
                with open(os.path.join(valid_dev, fname), 'w') as fd:
                    fd.write(val)
            for fname, val in [
                ('bInterfaceNumber', '00\n'),
                ('bInterfaceClass', 'ff\n'),
                ('bInterfaceSubClass', 'ff\n'),
                ('bInterfaceProtocol', '30\n'),
                ('bNumEndpoints', '02\n'),
            ]:
                with open(os.path.join(valid_intf, fname), 'w') as fd:
                    fd.write(val)

            # 2. Entry with non-hex idVendor (ValueError)
            bad_hex_dev = os.path.join(tmpdir, '1-2')
            bad_hex_intf = os.path.join(bad_hex_dev, '1-2:1.0')
            bad_hex_tty = os.path.join(bad_hex_intf, 'ttyUSB1')
            os.makedirs(bad_hex_tty)
            with open(os.path.join(bad_hex_dev, 'idVendor'), 'w') as fd:
                fd.write('ZZZZ\n')
            with open(
                os.path.join(bad_hex_intf, 'bInterfaceClass'), 'w'
            ) as fd:
                fd.write('ff\n')

            # 3. Entry missing idProduct (FileNotFoundError)
            missing_attr_dev = os.path.join(tmpdir, '1-3')
            missing_attr_intf = os.path.join(missing_attr_dev, '1-3:1.0')
            missing_attr_tty = os.path.join(missing_attr_intf, 'ttyUSB2')
            os.makedirs(missing_attr_tty)
            with open(os.path.join(missing_attr_dev, 'idVendor'), 'w') as fd:
                fd.write('05c6\n')
            with open(
                os.path.join(missing_attr_intf, 'bInterfaceClass'), 'w'
            ) as fd:
                fd.write('ff\n')

            # 4. Entry where tty subdir disappears during scandir (FileNotFoundError)
            vanished_dev = os.path.join(tmpdir, '1-4')
            vanished_intf = os.path.join(vanished_dev, '1-4:1.0')
            vanished_tty = os.path.join(vanished_intf, 'tty')
            os.makedirs(vanished_intf)
            for fname, val in [
                ('idVendor', '05c6\n'),
                ('idProduct', '9008\n'),
                ('busnum', '1\n'),
                ('devnum', '6\n'),
            ]:
                with open(os.path.join(vanished_dev, fname), 'w') as fd:
                    fd.write(val)
            for fname, val in [
                ('bInterfaceNumber', '00\n'),
                ('bInterfaceClass', 'ff\n'),
                ('bInterfaceSubClass', 'ff\n'),
                ('bInterfaceProtocol', '30\n'),
                ('bNumEndpoints', '02\n'),
            ]:
                with open(os.path.join(vanished_intf, fname), 'w') as fd:
                    fd.write(val)

            glob_results = [
                bad_hex_tty,
                missing_attr_tty,
                vanished_tty,
                valid_tty,
            ]
            with mock.patch.object(
                self.devfinder_mod, 'glob', return_value=glob_results
            ):
                finder = self.devfinder_mod.SysbusMountFinder()

        self.assertEqual(len(finder.mount_entries), 1)
        entry = finder.mount_entries[0]
        self.assertEqual(entry.vendor_id, 0x05C6)
        self.assertEqual(entry.product_id, 0x9008)
        self.assertEqual(entry.bus_number, 1)
        self.assertEqual(entry.dev_number, 5)
        self.assertEqual(entry.chardev_path, '/dev/ttyUSB0')

    def test_find_endpoints_sets_not_found_reason_when_endpoint_missing(self):
        in_ep = types.SimpleNamespace(bEndpointAddress=0x81)
        out_ep = types.SimpleNamespace(bEndpointAddress=0x01)

        # Missing write endpoint
        dev_intf = self.devfinder_mod.PyusbDevInterface()
        dev_intf.interface = object()
        with mock.patch.object(
            self.devfinder_mod, 'find_descriptor', side_effect=[in_ep, None]
        ):
            dev_intf._find_endpoints()
        self.assertEqual(
            dev_intf.not_found_reason,
            self.devfinder_mod.PyusbDevNotFoundReason.endpoints_not_found,
        )

        # Missing read endpoint
        dev_intf = self.devfinder_mod.PyusbDevInterface()
        dev_intf.interface = object()
        with mock.patch.object(
            self.devfinder_mod, 'find_descriptor', side_effect=[None, out_ep]
        ):
            dev_intf._find_endpoints()
        self.assertEqual(
            dev_intf.not_found_reason,
            self.devfinder_mod.PyusbDevNotFoundReason.endpoints_not_found,
        )

    def test_pyusb_connector_guards_against_none_endpoints(self):
        dev_intf = self.devfinder_mod.PyusbDevInterface()
        dev_intf.read_endpoint = None
        dev_intf.write_endpoint = None

        with mock.patch.object(self.pyusb_mod, 'error') as mock_error:
            with self.assertRaises(SystemExit):
                self.pyusb_mod.UsbModemPyusbConnector(dev_intf)
        mock_error.assert_called_once()

        # Also verify send_request and read_loop never raise AttributeError
        connector = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        connector.dev_intf = dev_intf
        connector.shutdown_event = threading.Condition()

        with mock.patch.object(self.pyusb_mod, 'error'):
            with self.assertRaises(SystemExit):
                connector.send_request(0x00, b'')
            with self.assertRaises(SystemExit):
                connector.read_loop()

    def test_pyusb_send_request_usb_error_fails_fast_in_send_recv(self):
        usb_error_cls = self.pyusb_mod.USBError

        class _FailingWriteEndpoint:
            def __init__(self):
                self.calls = 0

            def write(self, data):
                self.calls += 1
                raise usb_error_cls('device disconnected')

        connector = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        self.base_input_mod.BaseInput.__init__(connector)
        write_ep = _FailingWriteEndpoint()
        connector.dev_intf = types.SimpleNamespace(
            device=None,
            read_endpoint=types.SimpleNamespace(wMaxPacketSize=0x200),
            write_endpoint=write_ep,
        )

        wait_spy = mock.Mock(return_value=False)
        notify_spy = mock.Mock()
        connector.event_diag_response_received.wait = wait_spy
        connector.shutdown_event.notify = notify_spy

        with mock.patch.object(self.pyusb_mod, 'error') as mock_error:
            with self.assertRaises(SystemExit):
                connector.send_recv(0x00, b'\x01\x02')

        # Failed immediately on the first attempt without waiting 4 x 5s.
        self.assertEqual(write_ep.calls, 1)
        wait_spy.assert_not_called()
        notify_spy.assert_called_once_with()
        mock_error.assert_called_once()
        self.assertIn("Can't write to the USB device", mock_error.call_args[0][0])
