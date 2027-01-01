"""Unit and composition tests for QCSuper's shared framing and reassembly pipeline."""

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


def _pack_val_stub(*items):
    """Minimal pack_val implementation matching pycrate_core.utils.pack_val."""
    bitstring = ""
    for _val_type, value, bitlen in items:
        if bitlen > 0:
            bitstring += format(value & ((1 << bitlen) - 1), f"0{bitlen}b")
    pad = (-len(bitstring)) % 8
    if pad:
        bitstring += "0" * pad
    raw = int(bitstring, 2).to_bytes(len(bitstring) // 8, "big") if bitstring else b""
    return (raw, len(bitstring))


def _missing_pycrate_stubs():
    """Return minimal pycrate stubs when pycrate is absent in the test env."""
    stubs = {}
    try:
        importlib.import_module("pycrate_core.utils")
        importlib.import_module("pycrate_asn1dir.RRC3G")
        return stubs
    except ImportError:
        pass

    pycrate_core = types.ModuleType("pycrate_core")
    pycrate_core_utils = types.ModuleType("pycrate_core.utils")
    pycrate_core_utils.pack_val = _pack_val_stub
    pycrate_core_utils.TYPE_UINT = 0

    class _DummyASN1:
        def __init__(self, name):
            self.name = name
            self._val = {}

        def from_uper(self, data):
            self._val = {"raw": data}

        def __call__(self):
            return self._val

    class _DummyElem:
        def __init__(self):
            self._cache = {}

        def __getattr__(self, name):
            if name not in self._cache:
                self._cache[name] = _DummyASN1(name)
            return self._cache[name]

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


class _MemoryFile(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.appending_to_file = False
        self.flush_calls = 0

    def flush(self):
        self.flush_calls += 1
        super().flush()


def _make_dpl_fragment(ifname, seq_num, frag_index, is_last, data):
    flags = 0x80 if is_last else 0x00
    header = struct.pack(">HHBBBB", 0x0001, ifname, seq_num, 0x00, frag_index, flags)
    return header + data


class TestQcsuperFramingPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.framing = importlib.import_module("qcsuper.protocol.framing")
        cls.gsmtap = importlib.import_module("qcsuper.protocol.gsmtap")
        cls.log_types = importlib.import_module("qcsuper.protocol.log_types")
        cls.mixin_mod = importlib.import_module("qcsuper.modules._enable_log_mixin")
        cls.decoded_sibs_mod = importlib.import_module(
            "qcsuper.modules.decoded_sibs_dump"
        )
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    # --- Direct tests for multi-RAT payload slicers ---

    def test_parse_wcdma_signalling_valid_ignored_and_truncated(self):
        body = b"\xde\xad\xbe\xef"
        arfcn_psc = struct.pack("<HH", 10700, 99)

        # Explicit ARFCN/PSC uplink with trailing padding
        raw = (
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_UL_DCCH, 3, len(body))
            + arfcn_psc
            + body
            + b"\x00\x00"
        )
        frame = self.framing.parse_wcdma_signalling(raw)
        self.assertEqual(frame.channel_type, self.log_types.RRCLOG_SIG_UL_DCCH)
        self.assertEqual(frame.radio_bearer, 3)
        self.assertEqual(frame.payload, body)
        self.assertTrue(frame.is_uplink)

        # Ignored channels return None
        for ignored_ch in (
            254,
            255,
            0x89,
            0xF0,
            self.log_types.RRCLOG_EXTENSION_SIB,
            self.log_types.RRCLOG_SIB_CONTAINER,
        ):
            self.assertIsNone(
                self.framing.parse_wcdma_signalling(struct.pack("<BBH", ignored_ch, 0, 0))
            )
        # Explicit ARFCN/PSC + RRCLOG_SIB_CONTAINER also returns None
        self.assertIsNone(
            self.framing.parse_wcdma_signalling(
                struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIB_CONTAINER, 0, 0)
                + arfcn_psc
            )
        )

        # Truncated header, truncated ARFCN/PSC, declared length overflow
        for bad in (
            b"\x01\x02",
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_DL_DCCH, 0, 2) + b"\x00\x00",
            struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_DCCH, 0, 10) + b"\xaa\xbb",
        ):
            with self.assertRaises(self.framing.FramingError):
                self.framing.parse_wcdma_signalling(bad)

    def test_parse_gsm_rr_signalling_pseudo_length_and_bounds(self):
        # BCCH strips 1-byte L2 pseudo-length and trims trailing padding
        bcch_raw = struct.pack("<BBB", self.log_types.BCCH, 0x01, 3) + b"\x05\xaa\xbb\xff"
        frame = self.framing.parse_gsm_rr_signalling(bcch_raw)
        self.assertEqual(frame.gsmtap_channel_type, self.gsmtap.GSMTAP_CHANNEL_BCCH)
        self.assertEqual(frame.interface_type, self.gsmtap.GSMTAP_TYPE_ABIS)
        self.assertEqual(frame.payload, b"\xaa\xbb")
        self.assertTrue(frame.is_uplink)

        # Downlink SDCCH (0x80 bit set => downlink)
        sdcch_raw = struct.pack("<BBB", 0x80 | self.log_types.SDCCH, 0x02, 2) + b"\x11\x22"
        dl_frame = self.framing.parse_gsm_rr_signalling(sdcch_raw)
        self.assertFalse(dl_frame.is_uplink)
        self.assertEqual(dl_frame.payload, b"\x11\x22")

        # Truncated header, declared length overflow, unknown channel, 0/1-byte BCCH/CCCH
        for bad in (
            b"\x01\x02",
            struct.pack("<BBB", self.log_types.SDCCH, 0x01, 5) + b"\x11\x22",
            struct.pack("<BBB", 0x7E, 0x01, 2) + b"\x11\x22",
            struct.pack("<BBB", self.log_types.BCCH, 0x01, 1) + b"\x05",
            struct.pack("<BBB", self.log_types.CCCH, 0x01, 1) + b"\x05",
            struct.pack("<BBB", self.log_types.BCCH, 0x01, 0),
        ):
            with self.assertRaises(self.framing.FramingError):
                self.framing.parse_gsm_rr_signalling(bad)

    def test_parse_gprs_mac_and_umts_nas_and_lte_nas_bounds(self):
        # GPRS valid with trailing padding
        gprs_raw = struct.pack("<BBB", self.log_types.DL_PACCH_CHANNEL, 0x01, 2) + b"\x10\x20\x99"
        gprs_frame = self.framing.parse_gprs_mac_signalling(gprs_raw)
        self.assertEqual(gprs_frame.payload, b"\x40\x10\x20")
        self.assertFalse(gprs_frame.is_uplink)

        # GPRS ignored cases
        self.assertIsNone(
            self.framing.parse_gprs_mac_signalling(
                struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, self.log_types.PACKET_CHANNEL_REQUEST, 0)
            )
        )
        self.assertIsNone(
            self.framing.parse_gprs_mac_signalling(struct.pack("<BBB", 255, 0x01, 0))
        )

        # GPRS truncated / unknown
        for bad in (
            b"\x04\x01",
            struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, 0x01, 6) + b"\x01\x02",
            struct.pack("<BBB", 0x77, 0x01, 1) + b"\x01",
        ):
            with self.assertRaises(self.framing.FramingError):
                self.framing.parse_gprs_mac_signalling(bad)

        # UMTS NAS valid with trailing padding
        umts_raw = struct.pack("<BI", 1, 3) + b"\x05\x08\x02\xde\xad"
        umts_frame = self.framing.parse_umts_nas_ota(umts_raw)
        self.assertEqual(umts_frame.payload, b"\x05\x08\x02")
        self.assertTrue(umts_frame.is_uplink)

        for bad in (b"\x01\x00\x00", struct.pack("<BI", 0, 10) + b"\x01\x02"):
            with self.assertRaises(self.framing.FramingError):
                self.framing.parse_umts_nas_ota(bad)

        # LTE NAS valid & truncated
        lte_nas = self.framing.parse_lte_nas_ota(
            self.log_types.LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
            b"\x01\x0a\x00\x00\x07\x41",
        )
        self.assertEqual(lte_nas.payload, b"\x07\x41")
        self.assertTrue(lte_nas.is_uplink)

        with self.assertRaises(self.framing.FramingError):
            self.framing.parse_lte_nas_ota(
                self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C, b"\x01\x02"
            )

    def test_parse_lte_rrc_ota_variants_and_errors(self):
        body = b"\xaa\xbb\xcc"
        # v25 with 4-byte SIB mask
        v25_sib = (
            struct.pack("<BBBHBH", 25, 15, 0, 0, 1, 200)
            + struct.pack("<IHBIH", 6300, 456, self.log_types.LTE_BCCH_DL_SCH_v14, 1, len(body))
            + body
        )
        frame = self.framing.parse_lte_rrc_ota(v25_sib)
        self.assertEqual(frame.gsmtap_channel_type, self.gsmtap.GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message)
        self.assertEqual(frame.payload, body)
        self.assertFalse(frame.is_uplink)

        # Ignored channel 254 returns None
        ignored = (
            struct.pack("<BBBBH", 14, 10, 0, 1, 100)
            + struct.pack("<IHBH", 1850, 123, 254, 1)
            + b"\x00"
        )
        self.assertIsNone(self.framing.parse_lte_rrc_ota(ignored))

        # Truncated declared length raises FramingError
        truncated = (
            struct.pack("<BBBBH", 8, 0, 0, 0, 1)
            + struct.pack("<IHBH", 1800, 0, self.log_types.LTE_DL_DCCH_v0, 20)
            + b"\x01\x02"
        )
        with self.assertRaises(self.framing.FramingError):
            self.framing.parse_lte_rrc_ota(truncated)

    # --- Direct unit tests for DplReassembler ---

    def test_dpl_reassembler_interleaved_ordering_validation_and_dedup(self):
        reassembler = self.framing.DplReassembler()

        ipv4_a = (
            struct.pack(">BBHHHBBH4s4s", 0x45, 0, 24, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x01", b"\x0a\x00\x00\x02")
            + b"AAAA"
        )
        ipv4_b = (
            struct.pack(">BBHHHBBH4s4s", 0x45, 0, 24, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x03", b"\x0a\x00\x00\x04")
            + b"BBBB"
        )

        # Interleaved fragments on two IFnames with trailing DPL padding on last fragment
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0001, 1, 0, False, ipv4_a[:12]), 1.0))
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0002, 5, 0, False, ipv4_b[:12]), 2.0))
        res_a = reassembler.process_fragment(_make_dpl_fragment(0x0001, 1, 1, True, ipv4_a[12:] + b"\x00\x00"), 1.5)
        res_b = reassembler.process_fragment(_make_dpl_fragment(0x0002, 5, 1, True, ipv4_b[12:] + b"\xff"), 2.5)
        self.assertEqual(res_a, (1.0, ipv4_a))
        self.assertEqual(res_b, (2.0, ipv4_b))

        # Cross-IFname duplicate is suppressed, same-IFname retransmission is kept
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0099, 9, 0, True, ipv4_a), 3.0))
        self.assertEqual(
            reassembler.process_fragment(_make_dpl_fragment(0x0001, 2, 0, True, ipv4_a), 3.5),
            (3.5, ipv4_a),
        )

        # Gap / out-of-order / duplicate frag_index drops and resets
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0010, 1, 0, False, ipv4_a[:10]), 4.0))
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0010, 1, 2, True, ipv4_a[10:]), 4.1))
        self.assertEqual(reassembler.buffers[0x0010][3], 0)

        # Truncated IPv4 and IPv6 rejected
        bad_ipv4 = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 100, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x01", b"\x0a\x00\x00\x02")
        bad_ipv6 = struct.pack(">IHBB16s16s", 0x60000000, 80, 17, 64, b"\x00" * 16, b"\x00" * 16) + b"\x00" * 4
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0010, 2, 0, True, bad_ipv4), 5.0))
        self.assertIsNone(reassembler.process_fragment(_make_dpl_fragment(0x0010, 3, 0, True, bad_ipv6), 5.1))
        self.assertIsNone(reassembler.process_fragment(b"\x00\x01\x02", 5.2))

        reassembler.reset()
        self.assertEqual(reassembler.buffers, {})

    # --- Direct unit tests for PcapRecordWriter ---

    def test_pcap_record_writer_snaplen_flushing_broken_pipe_and_close(self):
        with self.assertRaises(ValueError):
            self.framing.PcapRecordWriter(_MemoryFile(), snaplen=0)
        with self.assertRaises(ValueError):
            self.framing.PcapRecordWriter(_MemoryFile(), snaplen=65536)

        buf = _MemoryFile()
        writer = self.framing.PcapRecordWriter(buf, flush_record_interval=2)
        writer.write_global_header()
        self.assertEqual(buf.flush_calls, 1)

        magic, v_maj, v_min, _tz, _sig, snaplen, linktype = struct.unpack_from(
            "<IHHiIII", buf.getvalue(), 0
        )
        self.assertEqual((magic, v_maj, v_min, snaplen, linktype), (0xA1B2C3D4, 2, 4, 65535, 101))

        # 65575-byte IPv6 packet is capped at 65535 incl_len while preserving orig_len
        big_pkt = b"\x60" + b"\xab" * 65574
        self.assertTrue(writer.write_record(12.25, big_pkt))
        raw = buf.getvalue()
        ts_sec, ts_usec, incl_len, orig_len = struct.unpack_from("<IIII", raw, 24)
        self.assertEqual((ts_sec, ts_usec, incl_len, orig_len), (12, 250000, 65535, 65575))
        self.assertEqual(raw[40 : 40 + incl_len], big_pkt[:65535])

        # Idempotent close prevents subsequent writes
        writer.close()
        writer.close()
        self.assertTrue(writer.closed)
        self.assertTrue(writer.write_record(13.0, b"\x01\x02"))

        # BrokenPipeError returns False without raising
        class _BrokenPipe:
            closed = False

            def write(self, _data):
                raise BrokenPipeError("broken")

            def close(self):
                self.closed = True

        bp_writer = self.framing.PcapRecordWriter(_BrokenPipe())
        self.assertFalse(bp_writer.write_record(1.0, b"\x01\x02"))

    # --- Direct unit tests for SibReassembler & architecture composition ---

    def test_sib_reassembler_isolation_and_shared_wcdma_parser(self):
        warnings = []
        r1 = self.decoded_sibs_mod.SibReassembler(on_sib_decoding_error=lambda _e: None)
        r2 = self.decoded_sibs_mod.SibReassembler(on_sib_decoding_error=lambda _e: None)

        # Truncated WCDMA payload is rejected via shared parser
        self.assertEqual(
            r1.process_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 0, 10) + b"\x01\x02",
                b"",
                1.0,
                warn=warnings.append,
            ),
            [],
        )
        self.assertEqual(len(warnings), 1)
        self.assertIn("Truncated WCDMA_SIGNALLING_MESSAGE payload", warnings[0])

        # State buffers are per-instance
        self.assertIsNot(r1.bearer_to_sib_type_to_sib, r2.bearer_to_sib_type_to_sib)
        self.assertIsNot(
            r1.bearer_to_sib_schedule_to_sib_type, r2.bearer_to_sib_schedule_to_sib_type
        )
        r1.bearer_to_sib_schedule_to_sib_type[1]["k"] = "v"
        self.assertEqual(r2.bearer_to_sib_schedule_to_sib_type[1], {})
        r1.reset()
        self.assertEqual(dict(r1.bearer_to_sib_schedule_to_sib_type), {})

    def test_composition_hierarchy_and_instance_isolation(self):
        self.assertTrue(issubclass(self.pcap_mod.PcapDumper, self.mixin_mod.EnableLogMixin))
        self.assertFalse(
            issubclass(self.pcap_mod.PcapDumper, self.decoded_sibs_mod.DecodedSibsDumper)
        )
        self.assertTrue(issubclass(self.pcap_mod.WiresharkLive, self.pcap_mod.PcapDumper))

        with mock.patch.dict(os.environ, {"DONT_INSTALL_WIRESHARK_PLUGIN": "1"}):
            p1 = self.pcap_mod.PcapDumper(mock.MagicMock(), _MemoryFile(), False, False, True)
            p2 = self.pcap_mod.PcapDumper(mock.MagicMock(), _MemoryFile(), True, False, True)
            s1 = self.decoded_sibs_mod.DecodedSibsDumper(mock.MagicMock())

        self.assertIsInstance(p1._writer, self.framing.PcapRecordWriter)
        self.assertIsInstance(p1._dpl_reassembler, self.framing.DplReassembler)
        self.assertIsNone(p1._sib_reassembler)
        self.assertIsInstance(p2._sib_reassembler, self.decoded_sibs_mod.SibReassembler)
        self.assertIsInstance(s1._sib_reassembler, self.decoded_sibs_mod.SibReassembler)
        self.assertIsNot(p1._dpl_reassembler, p2._dpl_reassembler)
        self.assertIsNot(p2._sib_reassembler, s1._sib_reassembler)


if __name__ == "__main__":
    unittest.main()
