"""Unit tests for QCSuper HDLC framing, PyUSB read retries, and DPL IP reassembly."""

import importlib
import io
import os
import struct
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _fallback_mk_crc_fun(poly, initCrc=0, rev=True, xorOut=0):
    """Pure-Python CRC-16 fallback matching crcmod.mkCrcFun for offline tests."""
    mask = 0xFFFF
    poly_low = poly & mask

    if rev:
        rev_poly = 0
        for i in range(16):
            if poly_low & (1 << i):
                rev_poly |= 1 << (15 - i)

        def _crc(data):
            crc = (initCrc ^ xorOut) & mask
            for byte in data:
                crc ^= byte
                for _ in range(8):
                    if crc & 1:
                        crc = (crc >> 1) ^ rev_poly
                    else:
                        crc >>= 1
            return (crc ^ xorOut) & mask

        return _crc

    def _crc_nonrev(data):
        crc = (initCrc ^ xorOut) & mask
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                if crc & 0x8000:
                    crc = ((crc << 1) ^ poly_low) & mask
                else:
                    crc = (crc << 1) & mask
        return (crc ^ xorOut) & mask

    return _crc_nonrev


def _missing_optional_stubs():
    """Return minimal stubs for optional QCSuper dependencies absent in base env."""
    stubs = {}

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_mod = types.ModuleType("crcmod")
        crcmod_mod.mkCrcFun = _fallback_mk_crc_fun
        stubs["crcmod"] = crcmod_mod

    try:
        importlib.import_module("usb.core")
        importlib.import_module("usb.util")
    except ImportError:
        usb_mod = types.ModuleType("usb")
        usb_core = types.ModuleType("usb.core")
        usb_util = types.ModuleType("usb.util")

        class USBError(Exception):
            pass

        usb_core.USBError = USBError
        usb_core.find = lambda *args, **kwargs: None
        usb_core.Device = type("Device", (), {})
        usb_core.Configuration = type("Configuration", (), {})
        usb_core.Interface = type("Interface", (), {})
        usb_core.Endpoint = type("Endpoint", (), {})

        usb_util.dispose_resources = lambda *args, **kwargs: None
        usb_util.find_descriptor = lambda *args, **kwargs: None
        usb_util.endpoint_direction = lambda *args, **kwargs: 0
        usb_util.ENDPOINT_OUT = 0x00
        usb_util.ENDPOINT_IN = 0x80

        usb_mod.core = usb_core
        usb_mod.util = usb_util

        stubs["usb"] = usb_mod
        stubs["usb.core"] = usb_core
        stubs["usb.util"] = usb_util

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

    return stubs


class _MemoryPcapFile(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.appending_to_file = False

    def read_pcap_packets(self):
        raw = self.getvalue()
        packets = []
        offset = 24  # Skip 24-byte global PCAP header
        while offset + 16 <= len(raw):
            _ts_sec, _ts_usec, incl_len, _orig_len = struct.unpack_from(
                "<IIII", raw, offset
            )
            offset += 16
            packets.append(raw[offset : offset + incl_len])
            offset += incl_len
        return packets


def _build_dpl_payload(ifname, seq_num, frag_index, is_last, data):
    flags = 0x80 if is_last else 0x00
    return struct.pack(">HHBBBB", 0, ifname, seq_num, 0, frag_index, flags) + data


def _build_ipv4_packet(total_len, payload_len=None):
    if payload_len is None:
        payload_len = max(0, total_len - 20)
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,  # Version 4, IHL 5 (20 bytes)
        0,
        total_len,
        0x1234,
        0,
        64,
        17,  # UDP
        0,
        b"\x0a\x00\x00\x01",
        b"\x0a\x00\x00\x02",
    )
    return header + bytes(range(payload_len))


def _build_ipv6_packet(declared_payload_len, actual_payload_len=None):
    if actual_payload_len is None:
        actual_payload_len = declared_payload_len
    header = struct.pack(
        "!IHBB16s16s",
        0x60000000,  # Version 6
        declared_payload_len,
        17,  # UDP
        64,
        b"\x20\x01\x0d\xb8" + b"\x00" * 11 + b"\x01",
        b"\x20\x01\x0d\xb8" + b"\x00" * 11 + b"\x02",
    )
    return header + bytes(i % 256 for i in range(actual_payload_len))


class TestQcsuperFramingUsbAndDpl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_optional_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.hdlc_mod = importlib.import_module("qcsuper.inputs._hdlc_mixin")
        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.pyusb_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyusb")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")
        cls.log_types_mod = importlib.import_module("qcsuper.protocol.log_types")
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def test_hdlc_short_escaped_frame_raises_invalid_frame_error(self):
        mixin = self.hdlc_mod.HdlcMixin()
        for bad_frame in (b"\x7d\x5d\x7e", b"\x7d\x5d\x7d\x5e\x7e", b"\x7e"):
            with (
                self.subTest(bad_frame=bad_frame),
                self.assertRaises(mixin.InvalidFrameError),
            ):
                mixin.hdlc_decapsulate(bad_frame)

    def test_hdlc_empty_body_frame_raises_invalid_frame_error(self):
        mixin = self.hdlc_mod.HdlcMixin()
        with self.assertRaises(mixin.InvalidFrameError):
            mixin.hdlc_decapsulate(b"\x00\x00\x7e")

    def test_hdlc_valid_frame_roundtrip_with_escapes(self):
        mixin = self.hdlc_mod.HdlcMixin()
        for raw_payload in (b"\x00", b"\x7c\x7d\x7e\x01\x02"):
            with self.subTest(raw_payload=raw_payload):
                framed = mixin.hdlc_encapsulate(raw_payload)
                self.assertEqual(mixin.hdlc_decapsulate(framed), raw_payload)

    def test_dispatch_received_diag_packet_ignores_empty_and_short_multi_radio(self):
        base = self.base_input_mod.BaseInput()
        with mock.patch.object(base, "dispatch_diag_response") as mock_resp:
            base.dispatch_received_diag_packet(b"")
            short_multi = (
                bytes([self.messages_mod.DIAG_MULTI_RADIO_CMD_F]) + b"\x00" * 7
            )
            base.dispatch_received_diag_packet(short_multi)
            mock_resp.assert_not_called()

    def _make_pyusb_connector(self, read_side_effects):
        connector = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        self.base_input_mod.BaseInput.__init__(connector)
        connector.received_first_packet = False

        endpoint = types.SimpleNamespace(
            wMaxPacketSize=64,
            read=mock.Mock(side_effect=read_side_effects),
        )
        connector.dev_intf = types.SimpleNamespace(
            device=None,
            read_endpoint=endpoint,
        )
        return connector

    def test_pyusb_first_read_error_retries_without_unbound_local_error(self):
        mixin = self.hdlc_mod.HdlcMixin()
        expected_msg = b"\x00\x11\x22"
        framed = mixin.hdlc_encapsulate(expected_msg)
        usb_err = self.pyusb_mod.USBError("transient read error")

        class _StopLoop(BaseException):
            pass

        connector = self._make_pyusb_connector([usb_err, framed, _StopLoop()])
        dispatched = []
        connector.dispatch_received_diag_packet = dispatched.append

        with (
            mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep,
            self.assertRaises(_StopLoop),
        ):
            connector.read_loop()

        self.assertEqual(dispatched, [expected_msg])
        mock_sleep.assert_called_once_with(2)

    def test_pyusb_subsequent_read_error_does_not_duplicate_stale_bytes(self):
        mixin = self.hdlc_mod.HdlcMixin()
        expected_msg = b"\x00\xaa\xbb\xcc\xdd"
        framed = mixin.hdlc_encapsulate(expected_msg)
        split = len(framed) // 2
        usb_err = self.pyusb_mod.USBError("mid-frame error")

        class _StopLoop(BaseException):
            pass

        connector = self._make_pyusb_connector(
            [framed[:split], usb_err, framed[split:], _StopLoop()]
        )
        dispatched = []
        connector.dispatch_received_diag_packet = dispatched.append

        with (
            mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep,
            self.assertRaises(_StopLoop),
        ):
            connector.read_loop()

        self.assertEqual(dispatched, [expected_msg])
        mock_sleep.assert_called_once_with(2)

    def test_pyusb_exhausted_retries_exits(self):
        usb_err = self.pyusb_mod.USBError("disconnected")
        connector = self._make_pyusb_connector([usb_err, usb_err, usb_err, usb_err])

        with (
            mock.patch.object(self.pyusb_mod, "sleep") as mock_sleep,
            self.assertRaises(SystemExit),
        ):
            connector.read_loop()

        self.assertEqual(mock_sleep.call_count, 3)

    def _make_dumper(self):
        pcap_file = _MemoryPcapFile()
        diag_input = types.SimpleNamespace()
        with mock.patch.object(
            self.pcap_mod.PcapDumper, "install_wireshark_plugin", return_value=None
        ):
            dumper = self.pcap_mod.PcapDumper(
                diag_input=diag_input,
                pcap_file=pcap_file,
                reassemble_sibs=False,
                decrypt_nas=False,
                include_ip_traffic=True,
            )
        return dumper, pcap_file

    def test_dpl_missing_middle_fragment_drops_and_recovers_on_new_frag0(self):
        dumper, pcap_file = self._make_dumper()
        dpl_log = self.log_types_mod.LOG_DATA_PROTOCOL_LOGGING_C
        pkt = _build_ipv4_packet(32)

        # Fragment 0 followed by fragment 2 (missing fragment 1)
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0001, 1, 0, False, pkt[:12]), b"", 1.0
        )
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0001, 1, 2, True, pkt[24:]), b"", 1.1
        )

        self.assertEqual(pcap_file.read_pcap_packets(), [])
        self.assertEqual(dumper._dpl_seen_hashes, [])

        # Recovery when a fresh frag_index == 0 arrives on the same IFname
        dumper.on_log(dpl_log, _build_dpl_payload(0x0001, 2, 0, True, pkt), b"", 2.0)
        self.assertEqual(pcap_file.read_pcap_packets(), [pkt])

    def test_dpl_duplicate_fragment_drops_chain(self):
        dumper, pcap_file = self._make_dumper()
        dpl_log = self.log_types_mod.LOG_DATA_PROTOCOL_LOGGING_C
        pkt = _build_ipv4_packet(36)

        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0002, 5, 0, False, pkt[:12]), b"", 1.0
        )
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0002, 5, 1, False, pkt[12:24]), b"", 1.1
        )
        # Duplicate frag_index == 1 instead of 2
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0002, 5, 1, True, pkt[24:]), b"", 1.2
        )

        self.assertEqual(pcap_file.read_pcap_packets(), [])
        self.assertEqual(dumper._dpl_seen_hashes, [])

    def test_dpl_drops_undersized_and_truncated_ipv4_and_ipv6(self):
        dumper, pcap_file = self._make_dumper()
        dpl_log = self.log_types_mod.LOG_DATA_PROTOCOL_LOGGING_C

        undersized_v4 = _build_ipv4_packet(total_len=12, payload_len=4)
        truncated_v4 = _build_ipv4_packet(total_len=60, payload_len=12)
        truncated_v6 = _build_ipv6_packet(
            declared_payload_len=40, actual_payload_len=10
        )

        for seq, bad_pkt in enumerate(
            (undersized_v4, truncated_v4, truncated_v6), start=1
        ):
            dumper.on_log(
                dpl_log,
                _build_dpl_payload(0x0003, seq, 0, True, bad_pkt),
                b"",
                float(seq),
            )

        self.assertEqual(pcap_file.read_pcap_packets(), [])
        self.assertEqual(dumper._dpl_seen_hashes, [])

    def test_dpl_valid_padded_ipv4_and_ipv6_trimmed_and_written(self):
        dumper, pcap_file = self._make_dumper()
        dpl_log = self.log_types_mod.LOG_DATA_PROTOCOL_LOGGING_C

        v4 = _build_ipv4_packet(28)
        v4_padded = v4 + b"\x00" * 8
        v6 = _build_ipv6_packet(12)
        v6_padded = v6 + b"\x00" * 6

        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0004, 1, 0, True, v4_padded), b"", 1.0
        )
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0004, 2, 0, True, v6_padded), b"", 2.0
        )

        self.assertEqual(pcap_file.read_pcap_packets(), [v4, v6])

    def test_dpl_valid_multifragment_reassembly(self):
        dumper, pcap_file = self._make_dumper()
        dpl_log = self.log_types_mod.LOG_DATA_PROTOCOL_LOGGING_C

        v4 = _build_ipv4_packet(36)
        padded = v4 + b"\x00" * 4

        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0005, 9, 0, False, padded[:14]), b"", 1.0
        )
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0005, 9, 1, False, padded[14:28]), b"", 1.1
        )
        dumper.on_log(
            dpl_log, _build_dpl_payload(0x0005, 9, 2, True, padded[28:]), b"", 1.2
        )

        self.assertEqual(pcap_file.read_pcap_packets(), [v4])


if __name__ == "__main__":
    unittest.main()
