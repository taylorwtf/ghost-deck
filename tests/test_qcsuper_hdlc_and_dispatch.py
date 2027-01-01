"""Unit tests for QCSuper HDLC bounds checks, packet dispatch guards, and TcpConnector."""

import importlib
import os
import struct
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _ccitt_crc16(data):
    """CCITT CRC-16 (poly 0x11021, init 0, rev=True, xorOut=0xFFFF) fallback."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
    return crc ^ 0xFFFF


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
    stubs = {}

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_mod = types.ModuleType("crcmod")
        crcmod_mod.mkCrcFun = lambda *args, **kwargs: _ccitt_crc16
        stubs["crcmod"] = crcmod_mod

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


class _FakeSocket:
    def __init__(self, chunks=()):
        self._chunks = iter(chunks)
        self.sent_all = []
        self.sent_partial = []
        self.closed = False

    def recv(self, _bufsize):
        try:
            return next(self._chunks)
        except StopIteration:
            return b""

    def sendall(self, data):
        self.sent_all.append(data)

    def send(self, data):
        self.sent_partial.append(data)
        return len(data)

    def close(self):
        self.closed = True


class TestQCSuperHdlcAndDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.hdlc_mod = importlib.import_module("qcsuper.inputs._hdlc_mixin")
        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_hdlc(self):
        class _HdlcTester(self.hdlc_mod.HdlcMixin):
            ccitt_crc16 = staticmethod(_ccitt_crc16)

        return _HdlcTester()

    def _make_tcp_connector(self, chunks=()):
        conn = self.tcp_mod.TcpConnector.__new__(self.tcp_mod.TcpConnector)
        conn.ccitt_crc16 = _ccitt_crc16
        conn.socket = _FakeSocket(chunks)
        conn.received_first_packet = False
        conn.packet_buffer = b""
        self.base_input_mod.BaseInput.__init__(conn)
        return conn

    # --- Requirement 1: HdlcMixin.hdlc_decapsulate ---

    def test_hdlc_decapsulate_rejects_short_escaped_and_empty_frames(self):
        hdlc = self._make_hdlc()
        invalid_frames = [
            b"\x7d\x5e\x7e",  # unescapes to 1 byte (0x7e)
            b"\x7d\x5d\x7e",  # unescapes to 1 byte (0x7d)
            b"\xff\xff\x7e",  # 2 bytes after stripping trailer (no payload byte)
            b"\x7d\x5e\x7d\x5d\x7e",  # unescapes to 2 bytes
            b"\x7e",  # empty after stripping trailer
            b"",  # empty input
        ]
        for frame in invalid_frames:
            with self.subTest(frame=frame):
                with self.assertRaises(hdlc.InvalidFrameError):
                    hdlc.hdlc_decapsulate(frame)

    def test_hdlc_decapsulate_rejects_missing_trailer(self):
        hdlc = self._make_hdlc()
        for frame in (b"\x00\x01\x02", b"\x00\x01\x02\x03\x04", b"\x7d\x5e"):
            with self.subTest(frame=frame):
                with self.assertRaises(hdlc.InvalidFrameError):
                    hdlc.hdlc_decapsulate(frame)

    def test_hdlc_roundtrip_minimal_and_escaped_payloads(self):
        hdlc = self._make_hdlc()
        for raw in (b"\x00", b"\x7e", b"\x7d", b"\x7d\x5e\x7e\x7d\x5d\x01"):
            with self.subTest(raw=raw):
                framed = hdlc.hdlc_encapsulate(raw)
                self.assertEqual(hdlc.hdlc_decapsulate(framed), raw)

    def test_hdlc_decapsulate_rejects_bad_crc(self):
        hdlc = self._make_hdlc()
        framed = bytearray(hdlc.hdlc_encapsulate(b"\x10\x01\x02\x03"))
        framed[1] ^= 0xFF
        with self.assertRaises(hdlc.InvalidFrameError):
            hdlc.hdlc_decapsulate(bytes(framed))

    # --- Requirement 2 & 3: BaseInput.dispatch_received_diag_packet bounds ---

    def test_dispatch_drops_empty_packet_with_warning(self):
        inp = self.base_input_mod.BaseInput()
        with (
            mock.patch.object(self.base_input_mod, "warning") as warn_mock,
            mock.patch.object(inp, "dispatch_diag_response") as resp_mock,
            mock.patch.object(inp, "dispatch_diag_log") as log_mock,
            mock.patch.object(inp, "dispatch_diag_message") as msg_mock,
        ):
            inp.dispatch_received_diag_packet(b"")

        warn_mock.assert_called_once()
        resp_mock.assert_not_called()
        log_mock.assert_not_called()
        msg_mock.assert_not_called()

    def test_dispatch_drops_truncated_diag_log_f_packets(self):
        inp = self.base_input_mod.BaseInput()
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F

        truncated_packets = [
            bytes([DIAG_LOG_F]),
            bytes([DIAG_LOG_F]) + b"\x00\x01",
            bytes([DIAG_LOG_F]) + b"\x00" * 14,
            # Valid outer+inner header claiming 32 bytes, but only 12 available
            struct.pack("<BBH", DIAG_LOG_F, 0, 32)
            + struct.pack("<HHQ", 32, 0xB0C0, 0),
        ]
        for pkt in truncated_packets:
            with self.subTest(pkt_len=len(pkt)):
                with (
                    mock.patch.object(self.base_input_mod, "warning") as warn_mock,
                    mock.patch.object(inp, "dispatch_diag_log") as log_mock,
                ):
                    inp.dispatch_received_diag_packet(pkt)

                warn_mock.assert_called_once()
                log_mock.assert_not_called()

    def test_dispatch_drops_truncated_multi_radio_packets(self):
        inp = self.base_input_mod.BaseInput()
        DIAG_MULTI_RADIO_CMD_F = self.messages_mod.DIAG_MULTI_RADIO_CMD_F

        for payload_len in range(8):
            with self.subTest(payload_len=payload_len):
                pkt = bytes([DIAG_MULTI_RADIO_CMD_F]) + b"\x00" * payload_len
                with (
                    mock.patch.object(self.base_input_mod, "warning") as warn_mock,
                    mock.patch.object(inp, "dispatch_diag_response") as resp_mock,
                ):
                    inp.dispatch_received_diag_packet(pkt)

                warn_mock.assert_called_once()
                resp_mock.assert_not_called()

    def test_dispatch_caps_multi_radio_recursion_depth(self):
        inp = self.base_input_mod.BaseInput()
        DIAG_MULTI_RADIO_CMD_F = self.messages_mod.DIAG_MULTI_RADIO_CMD_F
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F

        # Build a packet nested deeper than MAX_MULTI_RADIO_DEPTH
        depth = self.base_input_mod.MAX_MULTI_RADIO_DEPTH + 2
        pkt = bytes([DIAG_VERNO_F, 0x01])
        for _ in range(depth):
            pkt = bytes([DIAG_MULTI_RADIO_CMD_F]) + (b"\x00" * 7) + pkt

        with (
            mock.patch.object(self.base_input_mod, "warning") as warn_mock,
            mock.patch.object(inp, "dispatch_diag_response") as resp_mock,
        ):
            inp.dispatch_received_diag_packet(pkt)

        warn_mock.assert_called_once()
        resp_mock.assert_not_called()

    def test_dispatch_unwraps_valid_multi_radio_packet(self):
        inp = self.base_input_mod.BaseInput()
        DIAG_MULTI_RADIO_CMD_F = self.messages_mod.DIAG_MULTI_RADIO_CMD_F
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F

        inner = bytes([DIAG_VERNO_F, 0xAA, 0xBB])
        pkt = bytes([DIAG_MULTI_RADIO_CMD_F]) + (b"\x00" * 7) + inner

        with mock.patch.object(inp, "dispatch_diag_response") as resp_mock:
            inp.dispatch_received_diag_packet(pkt)

        resp_mock.assert_called_once_with(inner)

    # --- Requirement 4: Static async-opcode filtering ---

    def test_dispatch_ignores_known_async_opcodes(self):
        inp = self.base_input_mod.BaseInput()
        async_opcodes = (
            self.messages_mod.DIAG_EVENT_REPORT_F,
            self.messages_mod.DIAG_TRACE_EVENT_REPORT_F,
            self.messages_mod.DIAG_MSG_SMALL_F,
            self.messages_mod.DIAG_EXT_MSG_TERSE_XLATE_F,
            self.messages_mod.DIAG_QSH_TRACE_PAYLOAD_F,
        )
        for opcode in async_opcodes:
            with self.subTest(opcode=opcode):
                pkt = bytes([opcode, 0x01, 0x02, 0x03])
                with (
                    mock.patch.object(inp, "dispatch_diag_response") as resp_mock,
                    mock.patch.object(inp, "dispatch_diag_message") as msg_mock,
                ):
                    inp.dispatch_received_diag_packet(pkt)

                resp_mock.assert_not_called()
                msg_mock.assert_not_called()

    def test_dispatch_still_routes_unlisted_opcodes_to_response(self):
        inp = self.base_input_mod.BaseInput()
        pkt = bytes([self.messages_mod.DIAG_VERNO_F, 0x42])
        with mock.patch.object(inp, "dispatch_diag_response") as resp_mock:
            inp.dispatch_received_diag_packet(pkt)

        resp_mock.assert_called_once_with(pkt)

    # --- Requirement 5 & 6: TcpConnector.send_request and read_loop ---

    def test_tcp_connector_send_request_uses_sendall(self):
        conn = self._make_tcp_connector()
        expected = conn.hdlc_encapsulate(
            bytes([self.messages_mod.DIAG_VERNO_F]) + b"\x01\x02"
        )

        conn.send_request(self.messages_mod.DIAG_VERNO_F, b"\x01\x02")

        self.assertEqual(conn.socket.sent_all, [expected])
        self.assertEqual(conn.socket.sent_partial, [])

    def test_tcp_connector_read_loop_survives_malformed_hdlc_and_dispatch_errors(self):
        hdlc = self._make_hdlc()
        good_1 = bytes([self.messages_mod.DIAG_VERNO_F, 0x11])
        good_2 = bytes([self.messages_mod.DIAG_VERNO_F, 0x22])
        stream = (
            b"\x7d\x5e\x7e"  # short escaped frame
            + b"\xff\xff\x7e"  # 2-byte frame
            + hdlc.hdlc_encapsulate(good_1)
            + hdlc.hdlc_encapsulate(good_2)
        )
        conn = self._make_tcp_connector(chunks=[stream])

        dispatched = []

        def flaky_dispatch(pkt):
            if pkt == good_1:
                raise struct.error("simulated malformed unpack")
            dispatched.append(pkt)

        conn.dispatch_received_diag_packet = flaky_dispatch

        with mock.patch.object(self.tcp_mod, "warning") as warn_mock:
            conn.read_loop()

        self.assertEqual(dispatched, [good_2])
        self.assertTrue(conn.received_first_packet)
        warn_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
