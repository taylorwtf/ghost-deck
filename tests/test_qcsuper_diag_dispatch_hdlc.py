"""Regression tests for post-unescape HDLC validation and request-aware DIAG dispatch."""

import importlib
import os
import queue
import struct
import sys
import threading
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _missing_optional_stubs():
    """Return minimal crcmod/pycrate stubs when optional runtime deps are absent."""
    stubs = {}

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_stub = types.ModuleType("crcmod")

        def _mk_crc_fun(poly, initCrc=~0, rev=True, xorOut=0):
            mask = 0xFFFF
            init_val = initCrc & mask
            xor_val = xorOut & mask
            # Reflected CCITT-16 polynomial for 0x11021 is 0x8408
            ref_poly = 0x8408

            def _crc_fun(data, crc=init_val):
                reg = (crc ^ xor_val) & mask
                for b in data:
                    reg ^= b
                    for _ in range(8):
                        if reg & 1:
                            reg = (reg >> 1) ^ ref_poly
                        else:
                            reg >>= 1
                return (reg ^ xor_val) & mask

            return _crc_fun

        crcmod_stub.mkCrcFun = _mk_crc_fun
        stubs["crcmod"] = crcmod_stub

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
        importlib.import_module("usb.util")
    except ImportError:
        usb_pkg = types.ModuleType("usb")
        usb_util = types.ModuleType("usb.util")
        usb_util.find_descriptor = lambda *args, **kwargs: None
        usb_util.endpoint_direction = lambda *args, **kwargs: 0
        usb_util.ENDPOINT_OUT = 0
        usb_util.ENDPOINT_IN = 0x80
        usb_core = types.ModuleType("usb.core")
        usb_core.find = lambda *args, **kwargs: []
        usb_core.Device = object
        usb_core.Configuration = object
        usb_core.Interface = object
        usb_core.Endpoint = object
        usb_core.USBError = type("USBError", (Exception,), {})
        usb_pkg.util = usb_util
        usb_pkg.core = usb_core
        stubs["usb"] = usb_pkg
        stubs["usb.util"] = usb_util
        stubs["usb.core"] = usb_core

    return stubs


class TestHdlcDecapsulateValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_optional_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.hdlc_mod = importlib.import_module("qcsuper.inputs._hdlc_mixin")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def setUp(self):
        self.hdlc = self.hdlc_mod.HdlcMixin()

    def test_escaped_short_frame_raises_invalid_frame_error(self):
        with self.assertRaises(self.hdlc.InvalidFrameError):
            self.hdlc.hdlc_decapsulate(b"\x7d\x5e\x7e")

    def test_crc_only_frames_raise_invalid_frame_error(self):
        for frame in (b"\xff\xff\x7e", b"\x00\x00\x7e", b"\x7e"):
            with self.subTest(frame=frame):
                with self.assertRaises(self.hdlc.InvalidFrameError):
                    self.hdlc.hdlc_decapsulate(frame)

    def test_missing_trailer_raises_invalid_frame_error(self):
        for frame in (b"", b"\x10", b"\x10\x00\x00", b"\x00\x01\x02\x03"):
            with self.subTest(frame=frame):
                with self.assertRaises(self.hdlc.InvalidFrameError):
                    self.hdlc.hdlc_decapsulate(frame)

    def test_truncated_escape_sequence_raises_invalid_frame_error(self):
        for frame in (
            b"\x7d\x7e",
            b"\x10\x00\x00\x7d\x7e",
            b"\x7d\x5d\x7d\x7e",
        ):
            with self.subTest(frame=frame):
                with self.assertRaises(self.hdlc.InvalidFrameError):
                    self.hdlc.hdlc_decapsulate(frame)

    def test_bad_crc_raises_invalid_frame_error(self):
        valid = self.hdlc.hdlc_encapsulate(b"\x73\x00\x00\x00\x01")
        # Corrupt the first byte before the trailer
        corrupted = bytes([valid[0] ^ 0xFF]) + valid[1:]
        with self.assertRaises(self.hdlc.InvalidFrameError):
            self.hdlc.hdlc_decapsulate(corrupted)

    def test_roundtrip_with_escape_and_trailer_bytes(self):
        for raw in (
            b"\x00",
            b"\x7d\x7e\x7d\x5e\x7d\x5d",
            b"\x10\x00\x7e\x7d\x01\x02\x03",
        ):
            with self.subTest(raw=raw):
                framed = self.hdlc.hdlc_encapsulate(raw)
                self.assertEqual(self.hdlc.hdlc_decapsulate(framed), raw)


class TestDiagDispatchAndCorrelation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_optional_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_input(self):
        BaseInput = self.base_input_mod.BaseInput

        class _TestInput(BaseInput):
            def __init__(self):
                super().__init__()
                self.DIAG_TIMEOUT = 1.0
                self.DIAG_MAX_RETRANSMITS = 1
                self.sent = []
                self.rx_queue = queue.Queue()
                self._reader = None

            def start_reader(self):
                self._reader = threading.Thread(target=self._read_thread, daemon=True)
                self._reader.start()

            def stop_reader(self):
                if self._reader is not None:
                    self.rx_queue.put(None)
                    self._reader.join(timeout=2.0)
                    self._reader = None

            def read_loop(self):
                while True:
                    pkt = self.rx_queue.get()
                    if pkt is None:
                        return
                    self.dispatch_received_diag_packet(pkt)

            def send_request(self, req_opcode, req_payload):
                self.sent.append((req_opcode, req_payload))

        inp = _TestInput()
        self.addCleanup(inp.stop_reader)
        return inp

    def test_empty_and_truncated_packets_are_dropped_safely(self):
        inp = self._make_input()
        received_logs = []
        received_msgs = []

        class _CaptureModule:
            def on_log(self, log_type, log_payload, log_header, timestamp):
                received_logs.append((log_type, log_payload))

            def on_message(self, opcode, payload):
                received_msgs.append((opcode, payload))

        inp.add_module(_CaptureModule())

        # Empty packet
        inp.dispatch_received_diag_packet(b"")

        # Truncated DIAG_LOG_F payloads (< 15 payload bytes)
        for length in (0, 1, 3, 14):
            inp.dispatch_received_diag_packet(
                bytes([self.messages_mod.DIAG_LOG_F]) + b"\x00" * length
            )

        # Truncated DIAG_MULTI_RADIO_CMD_F payloads (<= 7 payload bytes)
        for length in (0, 4, 7):
            inp.dispatch_received_diag_packet(
                bytes([self.messages_mod.DIAG_MULTI_RADIO_CMD_F]) + b"\x00" * length
            )

        # Deeply nested DIAG_MULTI_RADIO_CMD_F packet
        nested = b"\x00"
        for _ in range(50):
            nested = bytes([self.messages_mod.DIAG_MULTI_RADIO_CMD_F]) + (b"\x00" * 7) + nested
        inp.dispatch_received_diag_packet(nested)

        self.assertEqual(received_logs, [])
        self.assertEqual(received_msgs, [])

        # Valid DIAG_LOG_F packet (15 payload bytes + 4 bytes body) still dispatches
        log_body = b"\xde\xad\xbe\xef"
        inner_len = 12 + len(log_body)
        valid_log = (
            struct.pack("<BBH", self.messages_mod.DIAG_LOG_F, 0, inner_len)
            + struct.pack("<HHQ", inner_len, 0xB0C0, 0)
            + log_body
        )
        inp.dispatch_received_diag_packet(valid_log)
        self.assertEqual(received_logs, [(0xB0C0, log_body)])

        # Valid single-wrapped DIAG_MULTI_RADIO_CMD_F dispatches inner log
        wrapped_log = (
            bytes([self.messages_mod.DIAG_MULTI_RADIO_CMD_F]) + (b"\x00" * 7) + valid_log
        )
        inp.dispatch_received_diag_packet(wrapped_log)
        self.assertEqual(len(received_logs), 2)

        # DIAG_MSG_SMALL_F routes to dispatch_diag_message
        inp.dispatch_received_diag_packet(
            bytes([self.messages_mod.DIAG_MSG_SMALL_F]) + b"hi"
        )
        self.assertEqual(received_msgs, [(self.messages_mod.DIAG_MSG_SMALL_F, b"hi")])

    def test_async_event_opcodes_never_call_dispatch_diag_response(self):
        inp = self._make_input()
        with mock.patch.object(inp, "dispatch_diag_response") as mock_resp:
            for opcode in (
                self.messages_mod.DIAG_EVENT_REPORT_F,
                self.messages_mod.DIAG_TRACE_EVENT_REPORT_F,
                self.messages_mod.DIAG_QSH_TRACE_PAYLOAD_F,
                self.messages_mod.DIAG_MSG_SMALL_F,
            ):
                inp.dispatch_received_diag_packet(bytes([opcode]) + b"\x01\x02\x03")
            mock_resp.assert_not_called()

    def test_unsolicited_response_when_no_request_pending_is_ignored(self):
        inp = self._make_input()
        inp.dispatch_received_diag_packet(
            bytes([self.messages_mod.DIAG_STATUS_F]) + b"\xaa\xbb"
        )
        self.assertIsNone(inp.raw_diag_response)

    def test_send_recv_ignores_interleaved_async_and_unknown_opcodes(self):
        inp = self._make_input()
        req_opcode = self.messages_mod.DIAG_LOG_CONFIG_F
        expected_payload = b"\x00\x00\x00\x01\x02\x03"

        def _send_with_interleaved(opcode, payload):
            inp.sent.append((opcode, payload))
            # Push async event report, unknown opcode, another mismatched opcode,
            # then the actual matching response.
            inp.rx_queue.put(bytes([self.messages_mod.DIAG_EVENT_REPORT_F]) + b"\x01\x02")
            inp.rx_queue.put(bytes([0xFE]) + b"\x99\x88")
            inp.rx_queue.put(bytes([self.messages_mod.DIAG_STATUS_F]) + b"\x11\x22")
            inp.rx_queue.put(bytes([req_opcode]) + expected_payload)

        inp.send_request = _send_with_interleaved
        inp.start_reader()

        resp_opcode, resp_payload = inp.send_recv(req_opcode, b"\x00\x00\x00\x00")
        self.assertEqual(resp_opcode, req_opcode)
        self.assertEqual(resp_payload, expected_payload)
        self.assertEqual(len(inp.sent), 1)
        self.assertIsNone(inp._pending_req_opcode)

    def test_send_recv_accept_error_and_retransmit_timeout(self):
        inp = self._make_input()
        req_opcode = self.messages_mod.DIAG_LOG_CONFIG_F

        def _send_bad_cmd(opcode, payload):
            inp.sent.append((opcode, payload))
            inp.rx_queue.put(bytes([self.messages_mod.DIAG_BAD_CMD_F]) + b"\x73")

        inp.send_request = _send_bad_cmd
        inp.start_reader()

        resp_opcode, resp_payload = inp.send_recv(
            req_opcode, b"\x00", accept_error=True
        )
        self.assertEqual(resp_opcode, self.messages_mod.DIAG_BAD_CMD_F)
        self.assertEqual(resp_payload, b"\x73")

        # Timeout preserves retransmit count and exits cleanly
        inp.sent.clear()
        inp.DIAG_TIMEOUT = 0.05
        inp.DIAG_MAX_RETRANSMITS = 2
        inp.send_request = lambda op, pl: inp.sent.append((op, pl))

        with self.assertRaises(SystemExit):
            inp.send_recv(req_opcode, b"\x00")

        self.assertEqual(len(inp.sent), 3)
        self.assertIsNone(inp._pending_req_opcode)


class TestTcpConnectorAndAdbSocketWrites(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_optional_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")
        cls.hdlc_mod = importlib.import_module("qcsuper.inputs._hdlc_mixin")
        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def test_tcp_connector_send_request_uses_sendall(self):
        conn = self.tcp_mod.TcpConnector.__new__(self.tcp_mod.TcpConnector)
        self.base_input_mod.BaseInput.__init__(conn)
        conn.socket = mock.MagicMock()

        conn.send_request(0x73, b"\x00\x00\x00\x01")

        expected = conn.hdlc_encapsulate(b"\x73\x00\x00\x00\x01")
        conn.socket.sendall.assert_called_once_with(expected)
        conn.socket.send.assert_not_called()

    def test_adb_connector_send_request_uses_sendall(self):
        adb_inp = self.adb_mod.AdbConnector.__new__(self.adb_mod.AdbConnector)
        self.base_input_mod.BaseInput.__init__(adb_inp)
        adb_inp._disposed = True
        adb_inp.socket = mock.MagicMock()

        adb_inp.send_request(0x73, b"\x00\x00\x00\x01")

        expected = adb_inp.hdlc_encapsulate(b"\x73\x00\x00\x00\x01")
        adb_inp.socket.sendall.assert_called_once_with(expected)
        adb_inp.socket.send.assert_not_called()

    def test_tcp_connector_read_loop_isolates_malformed_frames_and_dispatch_errors(self):
        conn = self.tcp_mod.TcpConnector.__new__(self.tcp_mod.TcpConnector)
        self.base_input_mod.BaseInput.__init__(conn)
        conn.packet_buffer = b""
        conn.received_first_packet = False

        valid_1 = conn.hdlc_encapsulate(b"\x1fbad_handler")
        valid_2 = conn.hdlc_encapsulate(b"\x1fafter_error")

        # Stream contains: partial escaped frame, CRC-only frame, truncated escape,
        # a valid frame whose dispatch raises RuntimeError, then a final valid frame, then EOF.
        stream = (
            b"\x7d\x5e\x7e"
            + b"\xff\xff\x7e"
            + b"\x10\x00\x7d\x7e"
            + valid_1
            + valid_2
        )

        class _FakeSocket:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def recv(self, _size):
                if self._chunks:
                    return self._chunks.pop(0)
                return b""

            def close(self):
                pass

        conn.socket = _FakeSocket([stream])
        seen = []

        def _flaky_dispatch(pkt):
            if pkt == b"\x1fbad_handler":
                raise RuntimeError("simulated module crash")
            seen.append(pkt)

        conn.dispatch_received_diag_packet = _flaky_dispatch
        conn.read_loop()

        self.assertEqual(seen, [b"\x1fafter_error"])
        self.assertTrue(conn.received_first_packet)


if __name__ == "__main__":
    unittest.main()
