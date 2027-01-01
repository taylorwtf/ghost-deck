"""Unit tests for shared HdlcStreamFramer, DiagPacketParser, and live QCSuper inputs."""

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


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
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
    """Sentinel BaseException to cleanly terminate infinite read loops in tests."""


class _FakeSocket:
    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self.sent_all = []
        self.send_called = False

    def recv(self, _bufsize):
        try:
            item = next(self._chunks)
        except StopIteration:
            return b""
        if isinstance(item, BaseException):
            raise item
        return item

    def send(self, _data):
        self.send_called = True
        raise AssertionError("send() must not be called; use sendall()")

    def sendall(self, data):
        self.sent_all.append(data)

    def close(self):
        pass


class _FakeUsbReadEndpoint:
    def __init__(self, chunks, max_packet_size=0x200):
        self._chunks = iter(chunks)
        self.wMaxPacketSize = max_packet_size

    def read(self, _size, timeout=0):
        item = next(self._chunks)
        if isinstance(item, BaseException):
            raise item
        return item


class _FakeSerial:
    def __init__(self, chunks):
        self._chunks = iter(chunks)

    def read(self, _size=1):
        try:
            item = next(self._chunks)
        except StopIteration:
            return b""
        if isinstance(item, BaseException):
            raise item
        return item


class TestHdlcStreamFramer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.framer_mod = importlib.import_module("qcsuper.inputs._hdlc_framer")
        cls.mixin_mod = importlib.import_module("qcsuper.inputs._hdlc_mixin")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def test_chunked_and_multi_frame_stream(self):
        warnings = []
        framer = self.framer_mod.HdlcStreamFramer(
            warn_fn=lambda msg, *a: warnings.append(msg % a if a else msg)
        )
        p1 = b"\x00hello"
        p2 = b"\x10\x7d\x7e\x5d\x5e\x7d\x5e"
        p3 = b"\x7c" + bytes(range(32))

        stream = b"".join(
            self.framer_mod.hdlc_escape_and_frame(p) for p in (p1, p2, p3)
        )

        # Feed 1 byte at a time to test arbitrary chunk boundaries including escapes & CRC.
        out = []
        for idx in range(len(stream)):
            out.extend(framer.feed(stream[idx : idx + 1]))

        self.assertEqual(out, [p1, p2, p3])
        self.assertEqual(framer.valid_frames, 3)
        self.assertEqual(framer.dropped_frames, 0)
        self.assertEqual(warnings, [])

        # Also test multiple frames delivered in a single chunk.
        out2 = list(framer.feed(stream))
        self.assertEqual(out2, [p1, p2, p3])
        self.assertEqual(framer.valid_frames, 6)

    def test_single_pass_unescape_and_dangling_escape(self):
        warnings = []
        framer = self.framer_mod.HdlcStreamFramer(
            warn_fn=lambda msg, *a: warnings.append(msg % a if a else msg)
        )
        # Payload containing literal 0x7d followed by 0x5e must survive round-trip.
        payload = b"\x00\x7d\x5e\x7d\x5d\x7e\x7d"
        framed = self.framer_mod.hdlc_escape_and_frame(payload)

        # Prepend a frame with a dangling trailing 0x7d before 0x7e.
        dangling = b"\x00\x01\x02\x7d\x7e"
        out = list(framer.feed(dangling + framed))

        self.assertEqual(out, [payload])
        self.assertEqual(framer.malformed_escape_frames, 1)
        self.assertEqual(framer.dropped_frames, 1)
        self.assertEqual(framer.valid_frames, 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("dropped=1", warnings[0])

    def test_partial_empty_short_and_bad_crc_frames_counted_without_crashing(self):
        warnings = []
        framer = self.framer_mod.HdlcStreamFramer(
            warn_fn=lambda msg, *a: warnings.append(msg % a if a else msg)
        )
        valid_payload = b"\x00\xde\xad\xbe\xef"
        valid_frame = self.framer_mod.hdlc_escape_and_frame(valid_payload)

        # Corrupt a byte in a valid frame to produce a bad CRC.
        bad_crc_frame = bytearray(valid_frame)
        bad_crc_frame[1] ^= 0xFF
        bad_crc_frame = bytes(bad_crc_frame)

        stream = (
            b"\x7e"  # empty frame
            + b"\x7d\x5e\x7e"  # 3 raw bytes -> 1 unescaped byte (short)
            + b"\xff\xff\x7e"  # 2 unescaped bytes (short, no payload)
            + b"\x00\x00\x7e"  # 2 unescaped bytes (short, CRC of empty)
            + b"midframe_garbage\x7e"  # partial/corrupt attach boundary (bad CRC)
            + bad_crc_frame  # bad CRC
            + valid_frame
        )

        out = list(framer.feed(stream))

        self.assertEqual(out, [valid_payload])
        self.assertEqual(framer.valid_frames, 1)
        self.assertEqual(framer.empty_frames, 1)
        self.assertEqual(framer.short_frames, 3)
        self.assertEqual(framer.bad_crc_frames, 2)
        self.assertEqual(framer.dropped_frames, 6)
        self.assertEqual(
            framer.stats,
            {
                "valid_frames": 1,
                "dropped_frames": 6,
                "empty_frames": 1,
                "short_frames": 3,
                "malformed_escape_frames": 0,
                "bad_crc_frames": 2,
                "oversized_frames": 0,
            },
        )

    def test_oversized_frame_caps_memory_and_resynchronizes(self):
        warnings = []
        framer = self.framer_mod.HdlcStreamFramer(
            max_frame_size=32,
            warn_fn=lambda msg, *a: warnings.append(msg % a if a else msg),
        )
        valid_payload = b"\x00\x11\x22\x33"
        valid_frame = self.framer_mod.hdlc_escape_and_frame(valid_payload)

        # Feed 3 chunks without 0x7e exceeding max_frame_size=32.
        self.assertEqual(list(framer.feed(b"A" * 20)), [])
        self.assertEqual(framer.buffered_bytes, 20)
        self.assertEqual(list(framer.feed(b"B" * 20)), [])
        self.assertEqual(framer.buffered_bytes, 0)
        self.assertEqual(list(framer.feed(b"C" * 50)), [])
        self.assertEqual(framer.buffered_bytes, 0)

        # Delimiter ends oversized run; valid frame immediately after is decoded.
        out = list(framer.feed(b"\x7e" + valid_frame))
        self.assertEqual(out, [valid_payload])
        self.assertEqual(framer.oversized_frames, 1)
        self.assertEqual(framer.dropped_frames, 1)
        self.assertEqual(framer.valid_frames, 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("32", warnings[0])
        self.assertIn("dropped=1", warnings[0])

    def test_hdlc_mixin_compatibility_wrappers_reject_malformed_frames(self):
        mixin = self.mixin_mod.HdlcMixin()
        payload = b"\x00\x7d\x7e\x12\x34"
        framed = mixin.hdlc_encapsulate(payload)
        self.assertEqual(mixin.hdlc_decapsulate(framed), payload)

        for bad_frame in (
            b"",
            b"\x7e",
            b"\x00\x00\x7e",
            b"\xff\xff\x7e",
            b"\x7d\x5e\x7e",  # previously raised struct.error
            b"\x00\x01\x02\x7d\x7e",  # dangling escape
            b"\x00\x01\x02",  # missing trailer (previously AssertionError)
            b"\x00\x01\x02\x03\x7e",  # bad CRC
        ):
            with self.subTest(bad_frame=bad_frame):
                with self.assertRaises(mixin.InvalidFrameError):
                    mixin.hdlc_decapsulate(bad_frame)


class TestDiagPacketParserAndBaseInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.parser_mod = importlib.import_module("qcsuper.protocol.diag_parser")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")
        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _build_log_packet(self, log_code=0xB0C0, payload=b"\xaa\xbb\xcc\xdd"):
        inner_len = 12 + len(payload)
        inner_hdr = struct.pack("<HHQ", inner_len, log_code, 12345)
        outer = struct.pack("<BBH", self.messages_mod.DIAG_LOG_F, 0, inner_len)
        return outer + inner_hdr + payload

    def _wrap_multi_radio(self, inner_packet):
        return (
            bytes([self.messages_mod.DIAG_MULTI_RADIO_CMD_F])
            + b"\x01\x02\x03\x04\x05\x06\x07"
            + inner_packet
        )

    def test_parser_rejects_empty_and_truncated_log_packets(self):
        parser = self.parser_mod.DiagPacketParser()
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F

        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(b"")
        self.assertEqual(ctx.exception.reason, "empty_packet")

        # Truncated outer/inner header (< 15 payload bytes)
        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(bytes([DIAG_LOG_F]) + b"\x00" * 10)
        self.assertEqual(ctx.exception.reason, "log_truncated_header")

        # Invalid inner_length < 12
        bad_inner = struct.pack("<BBH", DIAG_LOG_F, 0, 8) + struct.pack(
            "<HHQ", 8, 0xB0C0, 0
        )
        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(bad_inner)
        self.assertEqual(ctx.exception.reason, "log_invalid_inner_length")

        # Claimed inner_length exceeds available bytes
        trunc_body = (
            struct.pack("<BBH", DIAG_LOG_F, 0, 32)
            + struct.pack("<HHQ", 32, 0xB0C0, 0)
            + b"\x01\x02"
        )
        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(trunc_body)
        self.assertEqual(ctx.exception.reason, "log_truncated_payload")

        self.assertEqual(parser.dropped_packets, 4)

    def test_parser_handles_truncated_and_nested_multi_radio_packets(self):
        parser = self.parser_mod.DiagPacketParser(max_nesting_depth=3)
        DIAG_MULTI_RADIO_CMD_F = self.messages_mod.DIAG_MULTI_RADIO_CMD_F

        # Truncated multi-radio wrappers (0, 5, 7 payload bytes -> no inner byte)
        for plen in (0, 5, 7):
            with self.subTest(payload_len=plen):
                with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
                    parser.parse(bytes([DIAG_MULTI_RADIO_CMD_F]) + b"\x00" * plen)
                self.assertEqual(ctx.exception.reason, "multi_radio_truncated")

        # Valid nested multi-radio up to max_nesting_depth (3)
        log_pkt = self._build_log_packet(0xB0C0, b"\x01\x02\x03")
        nested_ok = self._wrap_multi_radio(
            self._wrap_multi_radio(self._wrap_multi_radio(log_pkt))
        )
        decoded = parser.parse(nested_ok)
        self.assertIsInstance(decoded, self.parser_mod.DiagLogPacket)
        self.assertEqual(decoded.log_type, 0xB0C0)
        self.assertEqual(decoded.log_payload, b"\x01\x02\x03")

        # Exceeding max_nesting_depth (4 wrappers > 3) raises DiagParseError, not RecursionError
        nested_too_deep = self._wrap_multi_radio(nested_ok)
        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(nested_too_deep)
        self.assertEqual(ctx.exception.reason, "multi_radio_max_depth")

    def test_parser_validates_diag_msg_and_classifies_async_events(self):
        parser = self.parser_mod.DiagPacketParser()

        # Truncated DIAG_EXT_MSG_F (< 19 payload bytes)
        with self.assertRaises(self.parser_mod.DiagParseError) as ctx:
            parser.parse(bytes([self.messages_mod.DIAG_EXT_MSG_F]) + b"\x00" * 8)
        self.assertEqual(ctx.exception.reason, "msg_truncated")

        # Valid DIAG_EXT_MSG_F (>= 19 payload bytes)
        ext_msg = bytes([self.messages_mod.DIAG_EXT_MSG_F]) + b"\x00" * 24
        decoded_msg = parser.parse(ext_msg)
        self.assertIsInstance(decoded_msg, self.parser_mod.DiagMessagePacket)
        self.assertEqual(decoded_msg.opcode, self.messages_mod.DIAG_EXT_MSG_F)
        self.assertEqual(len(decoded_msg.payload), 24)

        # Async event report packet
        ev_pkt = bytes([self.messages_mod.DIAG_EVENT_REPORT_F]) + b"\x02\x00\xaa\xbb"
        decoded_ev = parser.parse(ev_pkt)
        self.assertIsInstance(decoded_ev, self.parser_mod.DiagAsyncEventPacket)
        self.assertEqual(decoded_ev.opcode, self.messages_mod.DIAG_EVENT_REPORT_F)

    def test_base_input_send_recv_ignores_interleaved_event_reports_with_debug_log(
        self,
    ):
        BaseInput = self.base_input_mod.BaseInput
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F
        DIAG_EVENT_REPORT_F = self.messages_mod.DIAG_EVENT_REPORT_F
        DIAG_TRACE_EVENT_REPORT_F = self.messages_mod.DIAG_TRACE_EVENT_REPORT_F
        DIAG_BAD_CMD_F = self.messages_mod.DIAG_BAD_CMD_F

        class _MockInput(BaseInput):
            def __init__(self):
                super().__init__()
                self.DIAG_TIMEOUT = 1.0
                self.DIAG_MAX_RETRANSMITS = 0
                self._rx = queue.Queue()

            def read_loop(self):
                while True:
                    pkt = self._rx.get()
                    if pkt is None:
                        return
                    self.dispatch_received_diag_packet(pkt)

            def send_request(self, req_opcode, _req_payload):
                # Interleave unsolicited async events and a truncated packet before real reply.
                self._rx.put(bytes([DIAG_EVENT_REPORT_F]) + b"\x04\x00\x01\x02")
                self._rx.put(bytes([DIAG_TRACE_EVENT_REPORT_F]) + b"\x99")
                self._rx.put(bytes([req_opcode]) + b"verno-ok")

        inp = _MockInput()
        reader = threading.Thread(target=inp._read_thread, daemon=True)
        reader.start()
        self.addCleanup(lambda: (inp._rx.put(None), reader.join(timeout=2)))

        with (
            mock.patch.object(self.base_input_mod, "debug") as debug_mock,
            mock.patch.object(self.base_input_mod, "warning") as warn_mock,
            mock.patch.object(self.base_input_mod, "error") as err_mock,
        ):
            opcode, payload = inp.send_recv(DIAG_VERNO_F, b"")

        self.assertEqual(opcode, DIAG_VERNO_F)
        self.assertEqual(payload, b"verno-ok")
        self.assertTrue(debug_mock.called)
        warn_mock.assert_not_called()
        err_mock.assert_not_called()

        # Verify OPCODE_ERRORS match when accept_error=True.
        inp.send_request = lambda _op, _pl: inp._rx.put(
            bytes([DIAG_BAD_CMD_F]) + b"\x00"
        )
        err_op, err_pl = inp.send_recv(DIAG_VERNO_F, b"", accept_error=True)
        self.assertEqual(err_op, DIAG_BAD_CMD_F)
        self.assertEqual(err_pl, b"\x00")


class TestLiveInputsUseSharedFramerAndSendall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.framer_mod = importlib.import_module("qcsuper.inputs._hdlc_framer")
        cls.tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")
        cls.pyusb_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyusb")
        cls.pyserial_mod = importlib.import_module("qcsuper.inputs.usb_modem_pyserial")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _build_mixed_stream_chunks(self):
        p1 = b"\x00\x7d\x7e\x11"
        p2 = b"\x00\x22\x33\x44"
        f1 = self.framer_mod.hdlc_escape_and_frame(p1)
        f2 = self.framer_mod.hdlc_escape_and_frame(p2)
        # Split across corrupt/short/escaped/valid boundaries.
        stream = b"partial\x7e\x7d\x5e\x7e\xff\xff\x7e" + f1 + b"\x7e" + f2
        mid = len(stream) // 2
        return [stream[:mid], stream[mid:]], [p1, p2]

    def test_tcp_connector_uses_framer_and_sendall(self):
        chunks, expected = self._build_mixed_stream_chunks()
        conn = object.__new__(self.tcp_mod.TcpConnector)
        conn.socket = _FakeSocket(chunks)
        conn.received_first_packet = False
        dispatched = []
        conn.dispatch_received_diag_packet = dispatched.append

        with mock.patch.object(self.tcp_mod, "warning"):
            conn.read_loop()

        self.assertEqual(dispatched, expected)
        self.assertIsInstance(conn.hdlc_framer, self.framer_mod.HdlcStreamFramer)
        self.assertEqual(conn.hdlc_framer.valid_frames, 2)
        self.assertEqual(conn.hdlc_framer.dropped_frames, 4)

        conn.send_request(0x00, b"\xaa\xbb")
        self.assertFalse(conn.socket.send_called)
        self.assertEqual(
            conn.socket.sent_all,
            [self.framer_mod.hdlc_escape_and_frame(b"\x00\xaa\xbb")],
        )

    def test_adb_connector_uses_framer_and_sendall(self):
        chunks, expected = self._build_mixed_stream_chunks()
        conn = object.__new__(self.adb_mod.AdbConnector)
        conn._disposed = True
        conn.socket = _FakeSocket(chunks)
        conn.received_first_packet = False
        dispatched = []
        conn.dispatch_received_diag_packet = dispatched.append

        with (
            mock.patch.object(self.adb_mod, "warning"),
            mock.patch.object(self.adb_mod, "error"),
        ):
            conn.read_loop()

        self.assertEqual(dispatched, expected)
        self.assertIsInstance(conn.hdlc_framer, self.framer_mod.HdlcStreamFramer)
        self.assertEqual(conn.hdlc_framer.valid_frames, 2)
        self.assertEqual(conn.hdlc_framer.dropped_frames, 4)

        conn.send_request(0x00, b"\xcc\xdd")
        self.assertFalse(conn.socket.send_called)
        self.assertEqual(
            conn.socket.sent_all,
            [self.framer_mod.hdlc_escape_and_frame(b"\x00\xcc\xdd")],
        )

    def test_usb_modem_pyusb_uses_framer(self):
        chunks, expected = self._build_mixed_stream_chunks()
        conn = object.__new__(self.pyusb_mod.UsbModemPyusbConnector)
        conn.dev_intf = types.SimpleNamespace(
            device=None,
            read_endpoint=_FakeUsbReadEndpoint(chunks + [_StopLoop()]),
        )
        conn.received_first_packet = False
        dispatched = []
        conn.dispatch_received_diag_packet = dispatched.append

        with mock.patch.object(self.pyusb_mod, "warning"):
            with self.assertRaises(_StopLoop):
                conn.read_loop()

        self.assertEqual(dispatched, expected)
        self.assertIsInstance(conn.hdlc_framer, self.framer_mod.HdlcStreamFramer)
        self.assertEqual(conn.hdlc_framer.valid_frames, 2)
        self.assertEqual(conn.hdlc_framer.dropped_frames, 4)

    def test_usb_modem_pyserial_uses_framer(self):
        chunks, expected = self._build_mixed_stream_chunks()
        conn = object.__new__(self.pyserial_mod.UsbModemPyserialConnector)
        conn.device = "/dev/ttyUSB2"
        conn.serial = _FakeSerial(chunks + [_StopLoop()])
        conn.received_first_packet = False
        dispatched = []
        conn.dispatch_received_diag_packet = dispatched.append

        with mock.patch.object(self.pyserial_mod, "warning"):
            with self.assertRaises(_StopLoop):
                conn.read_loop()

        self.assertEqual(dispatched, expected)
        self.assertIsInstance(conn.hdlc_framer, self.framer_mod.HdlcStreamFramer)
        self.assertEqual(conn.hdlc_framer.valid_frames, 2)
        self.assertEqual(conn.hdlc_framer.dropped_frames, 4)


if __name__ == "__main__":
    unittest.main()
