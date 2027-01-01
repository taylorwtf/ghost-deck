"""Regression tests for QCSuper multi-RAT parsers, 3G SIB reassembly, and dispatch isolation."""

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


def _parse_pcap_raw_records(pcap_bytes):
    """Parse raw PCAP records as (incl_len, orig_len, payload) tuples."""
    assert len(pcap_bytes) >= 24, "Missing PCAP global header"
    offset = 24
    records = []
    while offset < len(pcap_bytes):
        _ts_sec, _ts_usec, incl_len, orig_len = struct.unpack_from(
            "<IIII", pcap_bytes, offset
        )
        offset += 16
        payload = pcap_bytes[offset : offset + incl_len]
        assert len(payload) == incl_len
        offset += incl_len
        records.append((incl_len, orig_len, payload))
    return records


def _make_dpl_fragment(ifname, seq_num, frag_index, is_last, data):
    """Build an 8-byte DPL header followed by fragment payload bytes."""
    flags = 0x80 if is_last else 0x00
    header = struct.pack(
        ">HHBBBB",
        0x0001,  # version/flags
        ifname,
        seq_num,
        0x00,  # type
        frag_index,
        flags,
    )
    return header + data


def _parse_pcap_gsmtap_packets(pcap_bytes):
    """Parse LINKTYPE_RAW IPv4/UDP/GSMTAP records from a PCAP byte buffer."""
    assert len(pcap_bytes) >= 24, "Missing PCAP global header"
    offset = 24
    records = []
    while offset < len(pcap_bytes):
        _ts_sec, _ts_usec, incl_len, _orig_len = struct.unpack_from(
            "<IIII", pcap_bytes, offset
        )
        offset += 16
        ip_pkt = pcap_bytes[offset : offset + incl_len]
        offset += incl_len
        # 20-byte IPv4 + 8-byte UDP + 16-byte GSMTAP
        gsmtap = ip_pkt[28:44]
        version, hdr_len, protocol, arfcn, sub_type = struct.unpack(
            ">BBBxHxx4xBxxx", gsmtap
        )
        assert version == 2 and hdr_len == 4
        payload = ip_pkt[44:]
        records.append(
            {
                "protocol": protocol,
                "arfcn": arfcn,
                "sub_type": sub_type,
                "payload": payload,
            }
        )
    return records


class TestQcsuperMultiRatParsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.dlf_mod = importlib.import_module("qcsuper.modules.dlf_dump")
        cls.decoded_sibs_mod = importlib.import_module(
            "qcsuper.modules.decoded_sibs_dump"
        )
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")
        cls.log_types = importlib.import_module("qcsuper.protocol.log_types")
        cls.gsmtap = importlib.import_module("qcsuper.protocol.gsmtap")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_pcap_dumper(
        self, reassemble_sibs=False, decrypt_nas=False, include_ip_traffic=False
    ):
        buf = _MemoryFile()
        with mock.patch.dict(os.environ, {"DONT_INSTALL_WIRESHARK_PLUGIN": "1"}):
            dumper = self.pcap_mod.PcapDumper(
                diag_input=mock.MagicMock(),
                pcap_file=buf,
                reassemble_sibs=reassemble_sibs,
                decrypt_nas=decrypt_nas,
                include_ip_traffic=include_ip_traffic,
            )
        return dumper, buf

    # --- Requirement 1: WCDMA 0x412F direction & explicit ARFCN/PSC ---

    def test_wcdma_uplink_explicit_arfcn_sets_gsmtap_uplink_bit(self):
        dumper, buf = self._make_pcap_dumper()
        rrc_body = b"\xde\xad\xbe\xef\x11"
        arfcn_psc = struct.pack("<HH", 10700, 123)

        # channel_type = 0x80 | RRCLOG_SIG_UL_CCCH (0x80)
        payload_ul_ccch = (
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_UL_CCCH, 0, len(rrc_body))
            + arfcn_psc
            + rrc_body
            + b"\x99\x88"  # trailing padding
        )
        # channel_type = 0x80 | RRCLOG_SIG_UL_DCCH (0x81)
        payload_ul_dcch = (
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_UL_DCCH, 2, len(rrc_body))
            + arfcn_psc
            + rrc_body
        )
        # channel_type = 0x80 | RRCLOG_SIG_DL_BCCH_BCH (0x84) -> downlink
        payload_dl_bch = (
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 0, len(rrc_body))
            + arfcn_psc
            + rrc_body
        )

        dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, payload_ul_ccch, b"", 1.0)
        dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, payload_ul_dcch, b"", 2.0)
        dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, payload_dl_bch, b"", 3.0)

        pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
        self.assertEqual(len(pkts), 3)

        self.assertEqual(pkts[0]["protocol"], self.gsmtap.GSMTAP_TYPE_UMTS_RRC)
        self.assertEqual(pkts[0]["arfcn"], 0x4000)
        self.assertEqual(pkts[0]["sub_type"], self.gsmtap.GSMTAP_RRC_SUB_UL_CCCH_Message)
        self.assertEqual(pkts[0]["payload"], rrc_body)

        self.assertEqual(pkts[1]["arfcn"], 0x4000)
        self.assertEqual(pkts[1]["sub_type"], self.gsmtap.GSMTAP_RRC_SUB_UL_DCCH_Message)
        self.assertEqual(pkts[1]["payload"], rrc_body)

        self.assertEqual(pkts[2]["arfcn"], 0x0000)
        self.assertEqual(pkts[2]["sub_type"], self.gsmtap.GSMTAP_RRC_SUB_BCCH_BCH_Message)
        self.assertEqual(pkts[2]["payload"], rrc_body)

    def test_wcdma_bcch_bch_explicit_arfcn_decodes_in_sib_dumper_and_pcap_reassemble(self):
        rrc_bytes = b"\xaa\xbb\xcc"
        sib_payload_int = 0x1234
        sib_payload_bits = 16
        arfcn_psc = struct.pack("<HH", 10700, 42)
        log_payload = (
            struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 1, len(rrc_bytes))
            + arfcn_psc
            + rrc_bytes
        )

        seen_rrc_bytes = []

        class _FakeBchMsg:
            def from_uper(self, data):
                seen_rrc_bytes.append(data)

            def __call__(self):
                return {
                    "message": {
                        "sfn-Prime": 10,
                        "payload": (
                            "completeSIB",
                            {
                                "sib-Type": "systemInformationBlockType1",
                                "sib-Data-fixed": (sib_payload_int, sib_payload_bits),
                            },
                        ),
                    }
                }

        class _FakeSib1:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {"cn-CommonGSM-MAP-NAS-SysInfo": self._data}

        fake_bch = _FakeBchMsg()
        fake_sib1 = _FakeSib1()

        with (
            mock.patch.object(
                self.decoded_sibs_mod.RRC3G.Class_definitions,
                "BCCH_BCH_Message",
                fake_bch,
                create=True,
            ),
            mock.patch.dict(
                self.decoded_sibs_mod.SIB_NAME_TO_CLASS,
                {"systemInformationBlockType1": fake_sib1},
            ),
        ):
            # 1) Standalone DecodedSibsDumper
            decoded_events = []
            errors = []
            sib_dumper = self.decoded_sibs_mod.DecodedSibsDumper(
                diag_input=mock.MagicMock(),
                on_decoded_sib=lambda *args: decoded_events.append(args),
                on_sib_decoding_error=lambda err: errors.append(err),
            )
            sib_dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, log_payload, b"", 100.0
            )
            self.assertEqual(errors, [])
            self.assertEqual(seen_rrc_bytes, [rrc_bytes])
            self.assertEqual(len(decoded_events), 1)
            self.assertEqual(decoded_events[0][0], "systemInformationBlockType1")
            self.assertEqual(decoded_events[0][2], b"\x12\x34")

            # 2) PcapDumper with --reassemble-sibs
            seen_rrc_bytes.clear()
            pcap_dumper, buf = self._make_pcap_dumper(reassemble_sibs=True)
            pcap_dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, log_payload, b"", 200.0
            )
            self.assertEqual(seen_rrc_bytes, [rrc_bytes])
            pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
            # First packet: raw BCCH_BCH RRC frame; second packet: reassembled SIB1
            self.assertEqual(len(pkts), 2)
            self.assertEqual(pkts[0]["sub_type"], self.gsmtap.GSMTAP_RRC_SUB_BCCH_BCH_Message)
            self.assertEqual(pkts[0]["payload"], rrc_bytes)
            self.assertEqual(pkts[1]["sub_type"], self.gsmtap.GSMTAP_RRC_SUB_SysInfoType1)
            self.assertEqual(pkts[1]["payload"], b"\x12\x34")

    # --- Requirement 2: Bounds checks across all multi-RAT handlers ---

    def test_truncated_multi_rat_payloads_drop_without_struct_error(self):
        dumper, buf = self._make_pcap_dumper(decrypt_nas=True)
        dumper.current_rat = "2g"

        truncated_cases = [
            (self.log_types.WCDMA_SIGNALLING_MESSAGE, b""),
            (self.log_types.WCDMA_SIGNALLING_MESSAGE, b"\x00\x01\x02"),
            # Explicit ARFCN/PSC flag set, but only 2 bytes after 4-byte base header
            (self.log_types.WCDMA_SIGNALLING_MESSAGE, struct.pack("<BBH", 0x80, 0, 4) + b"\x00\x00"),
            (self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C, b"\x00\x01"),
            (self.log_types.LOG_GPRS_MAC_SIGNALLING_MESSAGE_C, b"\x03\x00"),
            (self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, b"\x08\x01\x02"),
            # LTE RRC v25 requires 8-byte base header
            (self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, struct.pack("<BBBBH", 25, 0, 0, 0, 1)),
            # LTE RRC v8 base header present, truncated extended header
            (self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, struct.pack("<BBBBH", 8, 0, 0, 0, 1) + b"\x00" * 4),
            # LTE RRC declared length exceeds available payload bytes
            (
                self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C,
                struct.pack("<BBBBH", 8, 0, 0, 0, 1)
                + struct.pack("<IHBH", 1800, 0, self.log_types.LTE_DL_DCCH_v0, 50)
                + b"\xaa\xbb",
            ),
            (self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C, b"\x01\x02"),
            (self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C, b"\x01\x00\x00"),
        ]

        for log_type, payload in truncated_cases:
            with self.subTest(log_type=hex(log_type), length=len(payload)):
                if log_type == self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C:
                    dumper.current_rat = "2g"
                with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
                    dumper.on_log(log_type, payload, b"", 1.0)
                    self.assertEqual(mock_warn.call_count, 1)

        self.assertEqual(_parse_pcap_gsmtap_packets(buf.getvalue()), [])

        # Also verify DecodedSibsDumper handles truncated WCDMA payloads safely
        sib_dumper = self.decoded_sibs_mod.DecodedSibsDumper(
            diag_input=mock.MagicMock(),
            on_decoded_sib=lambda *args: None,
            on_sib_decoding_error=lambda err: None,
        )
        with mock.patch.object(self.decoded_sibs_mod, "warning") as mock_sib_warn:
            sib_dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, b"\x00\x01", b"", 1.0)
            sib_dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", 0x84, 0, 4) + b"\x01\x02",
                b"",
                1.0,
            )
            self.assertEqual(mock_sib_warn.call_count, 2)

    # --- Requirement 3: LTE RRC 0xB0C0 extended header, SIB mask, length slicing ---

    def test_lte_rrc_trailing_padding_does_not_shift_sib_mask_and_slices_length(self):
        dumper, buf = self._make_pcap_dumper()
        rrc_body = b"\x10\x20\x30\x40\x50\x60"
        trailing_padding = b"\x00\x00\x00\x00"

        # Case 1: ext_header_ver = 14 (4-byte freq), no SIB mask, 4 bytes trailing padding
        payload_no_sib_padded = (
            struct.pack("<BBBBH", 14, 10, 0, 1, 100)
            + struct.pack("<IHBH", 1850, 123, self.log_types.LTE_DL_DCCH_v14, len(rrc_body))
            + rrc_body
            + trailing_padding
        )

        # Case 2: ext_header_ver = 25 (8-byte base header, 4-byte freq), with 4-byte SIB mask
        payload_with_sib = (
            struct.pack("<BBBHBH", 25, 15, 0, 0, 1, 200)
            + struct.pack(
                "<IHBIH",
                6300,
                456,
                self.log_types.LTE_BCCH_DL_SCH_v14,
                0x00000001,  # SIB mask
                len(rrc_body),
            )
            + rrc_body
        )

        # Case 3: ext_header_ver = 4 (2-byte freq), no SIB mask, trailing padding
        payload_v4_padded = (
            struct.pack("<BBBBH", 4, 8, 0, 1, 50)
            + struct.pack("<HHBH", 300, 10, self.log_types.LTE_UL_DCCH_v0, len(rrc_body))
            + rrc_body
            + b"\xff\xff"
        )

        dumper.on_log(self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload_no_sib_padded, b"", 1.0)
        dumper.on_log(self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload_with_sib, b"", 2.0)
        dumper.on_log(self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload_v4_padded, b"", 3.0)

        pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
        self.assertEqual(len(pkts), 3)

        self.assertEqual(pkts[0]["protocol"], self.gsmtap.GSMTAP_TYPE_LTE_RRC)
        self.assertEqual(pkts[0]["sub_type"], self.gsmtap.GSMTAP_LTE_RRC_SUB_DL_DCCH_Message)
        self.assertEqual(pkts[0]["arfcn"], 0x0000)
        self.assertEqual(pkts[0]["payload"], rrc_body)

        self.assertEqual(pkts[1]["sub_type"], self.gsmtap.GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message)
        self.assertEqual(pkts[1]["payload"], rrc_body)

        self.assertEqual(pkts[2]["sub_type"], self.gsmtap.GSMTAP_LTE_RRC_SUB_UL_DCCH_Message)
        self.assertEqual(pkts[2]["arfcn"], 0x4000)
        self.assertEqual(pkts[2]["payload"], rrc_body)

    # --- Requirement 4: GPRS 0x5226 sets 2g RAT & UMTS NAS 0x713A slices payload ---

    def test_gprs_sets_2g_rat_and_umts_nas_slices_trailing_bytes(self):
        dumper, buf = self._make_pcap_dumper()
        self.assertIsNone(dumper.current_rat)

        # GPRS 0x5226 frame establishes 2g RAT context
        gprs_body = b"\x01\x02\x03"
        gprs_payload = (
            struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, 0x01, len(gprs_body))
            + gprs_body
        )
        dumper.on_log(
            self.log_types.LOG_GPRS_MAC_SIGNALLING_MESSAGE_C, gprs_payload, b"", 1.0
        )
        self.assertEqual(dumper.current_rat, "2g")

        # Subsequent UMTS NAS 0x713A frame with trailing padding must be emitted sliced
        nas_body = b"\x05\x08\x02\x11"
        nas_padding = b"\xde\xad\xbe\xef"
        nas_payload = struct.pack("<BI", 1, len(nas_body)) + nas_body + nas_padding
        dumper.on_log(
            self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C, nas_payload, b"", 2.0
        )

        pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
        self.assertEqual(len(pkts), 2)
        self.assertEqual(pkts[0]["protocol"], self.gsmtap.GSMTAP_TYPE_UM)
        self.assertEqual(pkts[1]["protocol"], self.gsmtap.GSMTAP_TYPE_ABIS)
        self.assertEqual(pkts[1]["sub_type"], self.gsmtap.GSMTAP_CHANNEL_SDCCH)
        self.assertEqual(pkts[1]["arfcn"], 0x4000)
        self.assertEqual(pkts[1]["payload"], nas_body)

    # --- Requirement 5: 3G SIB SFN=0 validation, 2048 wraparound, error resets ---

    def test_sib_validates_when_last_sfn_is_zero(self):
        sib = self.decoded_sibs_mod.SIB()
        errors = []

        # Segment 0 at sfn_prime = 0
        res = sib.add_segment_and_decode(
            radio_bearer=0,
            sfn_prime=0,
            sib_type="systemInformationBlockType1",
            segment_index=0,
            is_final=False,
            segment_data_int=0xAA,
            segment_data_bitlen=8,
            on_sib_decoding_error=errors.append,
        )
        self.assertIsNone(res)
        self.assertEqual(sib.last_sfn, 0)
        self.assertEqual(errors, [])

        # Segment 1 with an invalid jump (> 16) from last_sfn == 0 must trigger reset
        res = sib.add_segment_and_decode(
            radio_bearer=0,
            sfn_prime=100,
            sib_type="systemInformationBlockType1",
            segment_index=1,
            is_final=True,
            segment_data_int=0xBB,
            segment_data_bitlen=8,
            on_sib_decoding_error=errors.append,
        )
        self.assertIsNone(res)
        self.assertEqual(len(errors), 1)
        self.assertEqual(sib.segment_bitstrings, [])
        self.assertIsNone(sib.last_sfn)

    def test_sib_reassembly_across_2048_sfn_wraparound(self):
        sib = self.decoded_sibs_mod.SIB()
        errors = []

        class _FakeSib:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {"decoded": self._data}

        with mock.patch.dict(
            self.decoded_sibs_mod.SIB_NAME_TO_CLASS,
            {"systemInformationBlockType3": _FakeSib()},
        ):
            # Segment 0 at sfn_prime = 2046
            sib.add_segment_and_decode(
                0, 2046, "systemInformationBlockType3", 0, False, 0xAB, 8, errors.append
            )
            # Segment 1 wraps across 2048 to sfn_prime = 2 (delta = 4)
            result = sib.add_segment_and_decode(
                0, 2, "systemInformationBlockType3", 1, True, 0xCD, 8, errors.append
            )

        self.assertEqual(errors, [])
        self.assertIsNotNone(result)
        sib_type, sib_dict, sib_bytes = result
        self.assertEqual(sib_type, "systemInformationBlockType3")
        self.assertEqual(sib_bytes, b"\xab\xcd")
        self.assertEqual(sib_dict, {"decoded": b"\xab\xcd"})
        self.assertEqual(sib.segment_bitstrings, [])
        self.assertIsNone(sib.last_sfn)

    def test_sib_resets_state_on_unknown_extension_type_and_from_uper_failure(self):
        sib = self.decoded_sibs_mod.SIB()
        errors = []

        # 1) Unknown extensionType must reset state so next SIB can start at index 0
        res = sib.add_segment_and_decode(
            0, 10, "extensionType", 0, True, 0x11, 8, errors.append
        )
        self.assertIsNone(res)
        self.assertEqual(len(errors), 1)
        self.assertEqual(sib.segment_bitstrings, [])
        self.assertIsNone(sib.first_sfn)
        self.assertIsNone(sib.last_sfn)

        # 2) from_uper() failure must reset state so a subsequent valid SIB decodes cleanly
        class _FlakySib:
            def __init__(self):
                self.fail_next = True

            def from_uper(self, data):
                if self.fail_next:
                    self.fail_next = False
                    raise ValueError("corrupt ASN.1")
                self._data = data

            def __call__(self):
                return {"ok": self._data}

        flaky = _FlakySib()
        with mock.patch.dict(
            self.decoded_sibs_mod.SIB_NAME_TO_CLASS,
            {"systemInformationBlockType1": flaky},
        ):
            res_fail = sib.add_segment_and_decode(
                0, 20, "systemInformationBlockType1", 0, True, 0xFF, 8, errors.append
            )
            self.assertIsNone(res_fail)
            self.assertEqual(len(errors), 2)
            self.assertEqual(sib.segment_bitstrings, [])
            self.assertIsNone(sib.first_sfn)
            self.assertIsNone(sib.last_sfn)

            # Next valid SIB should decode with no spurious index/SFN mismatch error
            res_ok = sib.add_segment_and_decode(
                0, 200, "systemInformationBlockType1", 0, True, 0x42, 8, errors.append
            )
            self.assertEqual(len(errors), 2)
            self.assertIsNotNone(res_ok)
            self.assertEqual(res_ok[2], b"\x42")

    # --- Requirement 6: Exception isolation in BaseInput.dispatch_diag_log ---

    def test_dispatch_diag_log_isolates_failing_module_and_preserves_siblings(self):
        base_input = self.base_input_mod.BaseInput()

        class _FailingModule:
            def __init__(self):
                self.calls = 0

            def on_log(self, log_type, log_payload, log_header, timestamp):
                self.calls += 1
                raise struct.error("unpack requires a buffer of 6 bytes")

        failing = _FailingModule()
        dlf_buf = _MemoryFile()
        dlf_dumper = self.dlf_mod.DlfDumper(base_input, dlf_buf)

        base_input.modules = [failing, dlf_dumper]

        header = struct.pack("<HHQ", 16, self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, 0)
        payload1 = b"\x01\x02\x03\x04"
        payload2 = b"\x05\x06\x07\x08"

        with mock.patch.object(self.base_input_mod, "error") as mock_error:
            base_input.dispatch_diag_log(
                self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload1, header, 1.0
            )
            base_input.dispatch_diag_log(
                self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload2, header, 2.0
            )

        self.assertEqual(failing.calls, 2)
        self.assertEqual(mock_error.call_count, 2)
        # Sibling DlfDumper received both raw logs intact
        self.assertEqual(dlf_buf.getvalue(), header + payload1 + header + payload2)

    # --- DPL fragment ordering, IP length validation, and snaplen enforcement ---

    def test_dpl_out_of_order_gap_duplicate_fragments_drop_and_reset(self):
        dumper, buf = self._make_pcap_dumper(include_ip_traffic=True)
        dpl_log = self.log_types.LOG_DATA_PROTOCOL_LOGGING_C

        # Build a valid 28-byte IPv4 packet split into 3 fragments
        valid_ipv4 = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 28, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x01", b"\x0a\x00\x00\x02") + b"ABCDEFGH"
        frag0, frag1, frag2 = valid_ipv4[:10], valid_ipv4[10:20], valid_ipv4[20:]

        # 1) Gap: frag 0 then frag 2 (missing frag 1) -> dropped and reset
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 1, 0, False, frag0), b"", 1.0)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 1, 2, True, frag2), b"", 1.1)
        self.assertEqual(_parse_pcap_raw_records(buf.getvalue()), [])
        self.assertEqual(dumper._dpl_reassembly[0x0010][0], bytearray())
        self.assertIsNone(dumper._dpl_reassembly[0x0010][1])
        self.assertEqual(dumper._dpl_reassembly[0x0010][3], 0)

        # 2) Reordered: frag 0, frag 2, frag 1(last) -> dropped and reset
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 2, 0, False, frag0), b"", 2.0)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 2, 2, False, frag2), b"", 2.1)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 2, 1, True, frag1), b"", 2.2)
        self.assertEqual(_parse_pcap_raw_records(buf.getvalue()), [])
        self.assertEqual(dumper._dpl_reassembly[0x0010][3], 0)

        # 3) Duplicate fragment index: frag 0, frag 1, frag 1(last) -> dropped and reset
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 3, 0, False, frag0), b"", 3.0)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 3, 1, False, frag1), b"", 3.1)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 3, 1, True, frag1), b"", 3.2)
        self.assertEqual(_parse_pcap_raw_records(buf.getvalue()), [])
        self.assertEqual(dumper._dpl_reassembly[0x0010][3], 0)

        # 4) Recovery: subsequent valid in-order packet on the same ifname succeeds
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 4, 0, False, frag0), b"", 4.0)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 4, 1, False, frag1), b"", 4.1)
        dumper.on_log(dpl_log, _make_dpl_fragment(0x0010, 4, 2, True, frag2), b"", 4.2)
        records = _parse_pcap_raw_records(buf.getvalue())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0], (len(valid_ipv4), len(valid_ipv4), valid_ipv4))

    def test_dpl_drops_invalid_ipv4_and_truncated_ipv4_ipv6_packets(self):
        dumper, buf = self._make_pcap_dumper(include_ip_traffic=True)
        dpl_log = self.log_types.LOG_DATA_PROTOCOL_LOGGING_C

        # IPv4 with ip_total_len < 20 (12 bytes declared, 24 bytes actual)
        ipv4_too_small = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 12, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x01", b"\x0a\x00\x00\x02") + b"\x00" * 4
        # IPv4 with ip_total_len > len(packet) (100 bytes declared, 24 bytes actual)
        ipv4_truncated = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 100, 0, 0, 64, 17, 0, b"\x0a\x00\x00\x01", b"\x0a\x00\x00\x02") + b"\x00" * 4
        # IPv6 with ip_payload_len=200 (ip_total_len=240 > 48 bytes actual)
        ipv6_truncated = struct.pack(">IHBB16s16s", 0x60000000, 200, 17, 64, b"\x00" * 16, b"\x00" * 16) + b"\x11" * 8

        for idx, pkt in enumerate([ipv4_too_small, ipv4_truncated, ipv6_truncated]):
            dumper.on_log(
                dpl_log,
                _make_dpl_fragment(0x0020, idx + 1, 0, True, pkt),
                b"",
                float(idx + 1),
            )
            self.assertEqual(dumper._dpl_reassembly[0x0020][0], bytearray())
            self.assertIsNone(dumper._dpl_reassembly[0x0020][1])
            self.assertEqual(dumper._dpl_reassembly[0x0020][3], 0)

        self.assertEqual(_parse_pcap_raw_records(buf.getvalue()), [])

    def test_dpl_ipv6_65575_byte_packet_enforces_snaplen_and_preserves_orig_len(self):
        dumper, buf = self._make_pcap_dumper(include_ip_traffic=True)
        dpl_log = self.log_types.LOG_DATA_PROTOCOL_LOGGING_C

        # 40-byte IPv6 header + 65535-byte payload = 65575 bytes total
        ipv6_payload = bytes(range(256)) * (65535 // 256) + bytes(range(65535 % 256))
        ipv6_pkt = (
            struct.pack(">IHBB16s16s", 0x60000000, 65535, 17, 64, b"\xfe\x80" + b"\x00" * 14, b"\xfe\x80" + b"\x00" * 13 + b"\x01")
            + ipv6_payload
        )
        self.assertEqual(len(ipv6_pkt), 65575)

        chunk_size = 1500
        chunks = [ipv6_pkt[i : i + chunk_size] for i in range(0, len(ipv6_pkt), chunk_size)]
        for frag_idx, chunk in enumerate(chunks):
            is_last = frag_idx == len(chunks) - 1
            dumper.on_log(
                dpl_log,
                _make_dpl_fragment(0x0030, 7, frag_idx, is_last, chunk),
                b"",
                10.0 + frag_idx * 0.001,
            )

        records = _parse_pcap_raw_records(buf.getvalue())
        self.assertEqual(len(records), 1)
        incl_len, orig_len, captured = records[0]
        self.assertEqual(incl_len, 65535)
        self.assertEqual(orig_len, 65575)
        self.assertEqual(len(captured), 65535)
        self.assertEqual(captured, ipv6_pkt[:65535])

    # --- Oversized GSMTAP and NR RRC payloads ---

    def test_gsmtap_and_nr_rrc_payload_size_bounds(self):
        # Exact maximum sizes succeed
        max_gsmtap = self.gsmtap.build_gsmtap_ip(
            self.gsmtap.GSMTAP_TYPE_LTE_NAS,
            self.gsmtap.GSMTAP_LTE_NAS_PLAIN,
            b"\xaa" * 65491,
            False,
        )
        self.assertEqual(len(max_gsmtap), 65535)

        max_nr = self.gsmtap.build_nr_rrc_log_ip(b"\xbb" * 65507)
        self.assertEqual(len(max_nr), 65535)

        # 1 byte over maximum raises ValueError (not struct.error)
        with self.assertRaises(ValueError):
            self.gsmtap.build_gsmtap_ip(
                self.gsmtap.GSMTAP_TYPE_LTE_NAS,
                self.gsmtap.GSMTAP_LTE_NAS_PLAIN,
                b"\xaa" * 65492,
                False,
            )
        with self.assertRaises(ValueError):
            self.gsmtap.build_nr_rrc_log_ip(b"\xbb" * 65508)

    def test_pcap_dumper_and_wireshark_live_warn_and_skip_oversized_payloads(self):
        oversized_lte_nas = struct.pack("<BBBB", 1, 0, 0, 0) + (b"\xaa" * 65492)
        oversized_nr_rrc = b"\xbb" * 65508
        valid_nr_rrc = b"\x01\x02\x03\x04"

        # 1) PcapDumper
        dumper, buf = self._make_pcap_dumper(decrypt_nas=True)
        with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
            dumper.on_log(
                self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
                oversized_lte_nas,
                b"",
                1.0,
            )
            dumper.on_log(
                self.log_types.LOG_NR_RRC_OTA_MSG_LOG_C,
                oversized_nr_rrc,
                b"",
                2.0,
            )
            dumper.on_decoded_sib(
                "systemInformationBlockType1",
                {},
                b"\xcc" * 65492,
                10,
                3.0,
            )
            self.assertEqual(mock_warn.call_count, 3)

        # Stream remains healthy and writes subsequent valid packet
        dumper.on_log(
            self.log_types.LOG_NR_RRC_OTA_MSG_LOG_C,
            valid_nr_rrc,
            b"",
            4.0,
        )
        records = _parse_pcap_raw_records(buf.getvalue())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][0], 28 + len(valid_nr_rrc))

        # 2) WiresharkLive inherits identical handling
        ws_pipe = _MemoryFile()
        fake_proc = mock.MagicMock()
        fake_proc.stdin = ws_pipe
        with (
            mock.patch.dict(os.environ, {"DONT_INSTALL_WIRESHARK_PLUGIN": "1"}),
            mock.patch.object(self.pcap_mod, "which", return_value="/usr/bin/wireshark"),
            mock.patch.object(self.pcap_mod, "Popen", return_value=fake_proc),
        ):
            ws = self.pcap_mod.WiresharkLive(
                diag_input=mock.MagicMock(),
                reassemble_sibs=False,
                decrypt_nas=True,
                include_ip_traffic=False,
            )

        with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
            ws.on_log(
                self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
                oversized_lte_nas,
                b"",
                1.0,
            )
            ws.on_log(
                self.log_types.LOG_NR_RRC_OTA_MSG_LOG_C,
                oversized_nr_rrc,
                b"",
                2.0,
            )
            self.assertEqual(mock_warn.call_count, 2)

        ws.on_log(self.log_types.LOG_NR_RRC_OTA_MSG_LOG_C, valid_nr_rrc, b"", 3.0)
        ws_records = _parse_pcap_raw_records(ws_pipe.getvalue())
        self.assertEqual(len(ws_records), 1)

    # --- Multi-RAT declared-length truncation & GSM BCCH/CCCH guards ---

    def test_declared_length_truncation_and_short_gsm_bcch_ccch_warn_and_drop(self):
        dumper, buf = self._make_pcap_dumper()

        cases = [
            # WCDMA declared 10 bytes, only 3 available
            (
                self.log_types.WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_DCCH, 0, 10) + b"\x01\x02\x03",
            ),
            # WCDMA explicit ARFCN/PSC declared 10 bytes, only 2 bytes after ARFCN/PSC
            (
                self.log_types.WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIG_DL_DCCH, 0, 10)
                + struct.pack("<HH", 10700, 123)
                + b"\x01\x02",
            ),
            # GSM declared 8 bytes, only 3 available
            (
                self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C,
                struct.pack("<BBB", self.log_types.SDCCH, 0x01, 8) + b"\x01\x02\x03",
            ),
            # GSM BCCH with 1-byte payload (would become empty after stripping L2 pseudo-length)
            (
                self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C,
                struct.pack("<BBB", self.log_types.BCCH, 0x01, 1) + b"\x05",
            ),
            # GSM CCCH with 1-byte payload
            (
                self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C,
                struct.pack("<BBB", self.log_types.CCCH, 0x01, 1) + b"\x05",
            ),
            # GSM BCCH with 0-byte payload
            (
                self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C,
                struct.pack("<BBB", self.log_types.BCCH, 0x01, 0),
            ),
            # GPRS declared 6 bytes, only 2 available
            (
                self.log_types.LOG_GPRS_MAC_SIGNALLING_MESSAGE_C,
                struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, 0x01, 6) + b"\x01\x02",
            ),
            # UMTS NAS (2G context) declared 12 bytes, only 4 available
            (
                self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,
                struct.pack("<BI", 1, 12) + b"\x01\x02\x03\x04",
            ),
        ]

        for log_type, payload in cases:
            with self.subTest(log_type=hex(log_type), length=len(payload)):
                if log_type == self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C:
                    dumper.current_rat = "2g"
                with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
                    dumper.on_log(log_type, payload, b"", 1.0)
                    self.assertEqual(mock_warn.call_count, 1)

        self.assertEqual(_parse_pcap_raw_records(buf.getvalue()), [])

        # DecodedSibsDumper.on_log also rejects declared length > available bytes
        sib_dumper = self.decoded_sibs_mod.DecodedSibsDumper(
            diag_input=mock.MagicMock(),
            on_decoded_sib=lambda *args: None,
            on_sib_decoding_error=lambda err: None,
        )
        with mock.patch.object(self.decoded_sibs_mod, "warning") as mock_sib_warn:
            sib_dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 0, 10)
                + b"\xaa\xbb",
                b"",
                1.0,
            )
            self.assertEqual(mock_sib_warn.call_count, 1)

    # --- Instance-scoped SIB state & ASN.1 reset_val isolation ---

    def test_sib_state_is_isolated_per_instance_and_module_globals_removed(self):
        self.assertFalse(hasattr(self.decoded_sibs_mod, "bearer_to_sib_type_to_sib"))
        self.assertFalse(
            hasattr(self.decoded_sibs_mod, "bearer_to_sib_schedule_to_sib_type")
        )

        # Configure fake BCCH_BCH_Message to dispatch scripted RRC payloads by packet tag
        scripted_rrc = {
            b"S0": {
                "message": {
                    "sfn-Prime": 10,
                    "payload": (
                        "firstSegment",
                        {
                            "sib-Type": "systemInformationBlockType1",
                            "sib-Data-fixed": (0xAA, 8),
                        },
                    ),
                }
            },
            b"S1": {
                "message": {
                    "sfn-Prime": 12,
                    "payload": (
                        "lastSegmentShort",
                        {
                            "sib-Type": "systemInformationBlockType1",
                            "segmentIndex": 1,
                            "sib-Data-variable": (0xBB, 8),
                        },
                    ),
                }
            },
            b"MIB": {
                "message": {
                    "sfn-Prime": 20,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "masterInformationBlock",
                            "sib-Data-fixed": (0x11, 8),
                        },
                    ),
                }
            },
            b"EXT": {
                "message": {
                    "sfn-Prime": 32,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "extensionType",
                            "sib-Data-fixed": (0x22, 8),
                        },
                    ),
                }
            },
        }

        class _ScriptedBch:
            def __init__(self):
                self._val = None

            def from_uper(self, data):
                self._val = scripted_rrc[data]

            def __call__(self):
                return self._val

        class _FakeMib:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {
                    "v690NonCriticalExtensions": {
                        "v6b0NonCriticalExtensions": {
                            "masterInformationBlock-v6b0ext": {
                                "extSIBTypeInfoSchedulingInfo-List": [
                                    {
                                        "extensionSIB-Type": ("systemInfoType19", None),
                                        "schedulingInfo": {
                                            "scheduling": {
                                                "sib-Pos": ("rep64", 0),
                                                "segCount": 1,
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    }
                }

        class _FakeSimpleSib:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {"raw": self._data}

        def _wcdma_bch(tag):
            return (
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 1, len(tag))
                + tag
            )

        with (
            mock.patch.object(
                self.decoded_sibs_mod.RRC3G.Class_definitions,
                "BCCH_BCH_Message",
                _ScriptedBch(),
                create=True,
            ),
            mock.patch.dict(
                self.decoded_sibs_mod.SIB_NAME_TO_CLASS,
                {
                    "masterInformationBlock": _FakeMib(),
                    "systemInformationBlockType1": _FakeSimpleSib(),
                    "systemInfoType19": _FakeSimpleSib(),
                },
            ),
        ):
            # 1) Two DecodedSibsDumper instances do not share partial segments or schedules
            decoded_a, errors_a = [], []
            decoded_b, errors_b = [], []
            dumper_a = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda *args: decoded_a.append(args),
                on_sib_decoding_error=errors_a.append,
            )
            dumper_b = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda *args: decoded_b.append(args),
                on_sib_decoding_error=errors_b.append,
            )

            # Dumper A receives segment 0 and MIB (scheduling systemInfoType19)
            dumper_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S0"), b"", 1.0)
            dumper_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"MIB"), b"", 2.0)

            # Dumper B receives segment 1 (without segment 0) and extensionType (without MIB)
            dumper_b.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S1"), b"", 3.0)
            dumper_b.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT"), b"", 4.0)
            self.assertEqual(decoded_b, [])
            self.assertEqual(len(errors_b), 2)

            # Dumper A still completes its own segment 1 and extensionType cleanly
            dumper_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S1"), b"", 5.0)
            dumper_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT"), b"", 6.0)
            self.assertEqual(errors_a, [])
            self.assertEqual(
                [ev[0] for ev in decoded_a],
                ["masterInformationBlock", "systemInformationBlockType1", "systemInfoType19"],
            )

            # 2) Two PcapDumper instances with reassemble_sibs=True are also isolated
            pcap_a, buf_a = self._make_pcap_dumper(reassemble_sibs=True)
            pcap_b, buf_b = self._make_pcap_dumper(reassemble_sibs=True)

            pcap_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S0"), b"", 1.0)
            pcap_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"MIB"), b"", 2.0)

            # pcap_b receives S1 and EXT -> only the 2 raw RRC frames should be written, no leaked SIBs
            pcap_b.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S1"), b"", 3.0)
            pcap_b.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT"), b"", 4.0)
            pkts_b = _parse_pcap_gsmtap_packets(buf_b.getvalue())
            self.assertEqual(len(pkts_b), 2)
            self.assertTrue(
                all(p["sub_type"] == self.gsmtap.GSMTAP_RRC_SUB_BCCH_BCH_Message for p in pkts_b)
            )

            # pcap_a receives S1 and EXT -> decodes both reassembled SIBs in addition to raw RRC frames
            pcap_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"S1"), b"", 5.0)
            pcap_a.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT"), b"", 6.0)
            pkts_a = _parse_pcap_gsmtap_packets(buf_a.getvalue())
            sub_types_a = [p["sub_type"] for p in pkts_a]
            self.assertIn(self.gsmtap.GSMTAP_RRC_SUB_MasterInformationBlock, sub_types_a)
            self.assertIn(self.gsmtap.GSMTAP_RRC_SUB_SysInfoType1, sub_types_a)
            self.assertIn(self.gsmtap.GSMTAP_RRC_SUB_SysInfoType19, sub_types_a)

    def test_asn1_objects_call_reset_val_before_from_uper_to_prevent_stale_leak(self):
        class _StatefulBch:
            def __init__(self):
                self._val = {"stale": True}
                self.reset_calls = 0

            def reset_val(self):
                self.reset_calls += 1
                self._val = {}

            def from_uper(self, data):
                # Merge into existing _val to expose any missing reset_val()
                self._val["message"] = {
                    "sfn-Prime": 10,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "systemInformationBlockType1",
                            "sib-Data-fixed": (int.from_bytes(data, "big"), len(data) * 8),
                        },
                    ),
                }

            def __call__(self):
                return self._val

        class _StatefulSib1:
            def __init__(self):
                self._val = {"stale_field": "leaked"}
                self.reset_calls = 0

            def reset_val(self):
                self.reset_calls += 1
                self._val = {}

            def from_uper(self, data):
                # Merge into existing _val to expose any missing reset_val()
                self._val["decoded"] = data

            def __call__(self):
                return dict(self._val)

        fake_bch = _StatefulBch()
        fake_sib1 = _StatefulSib1()
        decoded = []
        errors = []

        with (
            mock.patch.object(
                self.decoded_sibs_mod.RRC3G.Class_definitions,
                "BCCH_BCH_Message",
                fake_bch,
                create=True,
            ),
            mock.patch.dict(
                self.decoded_sibs_mod.SIB_NAME_TO_CLASS,
                {"systemInformationBlockType1": fake_sib1},
            ),
        ):
            dumper = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda *args: decoded.append(args),
                on_sib_decoding_error=errors.append,
            )
            payload = (
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 0, 2)
                + b"\x12\x34"
            )
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, payload, b"", 1.0)

        self.assertEqual(errors, [])
        self.assertEqual(fake_bch.reset_calls, 1)
        self.assertEqual(fake_sib1.reset_calls, 1)
        self.assertEqual(len(decoded), 1)
        self.assertEqual(decoded[0][1], {"decoded": b"\x12\x34"})
        self.assertNotIn("stale_field", decoded[0][1])
        self.assertNotIn("stale", fake_bch())

    def _build_lte_rrc_ota_payload(self, ext_header_ver, channel_type, rrc_body=b"\xaa\xbb\xcc"):
        if ext_header_ver >= 25:
            prefix = struct.pack("<BBBHBH", ext_header_ver, 15, 0, 0, 1, 100)
        else:
            prefix = struct.pack("<BBBBH", ext_header_ver, 10, 0, 1, 100)
        freq_fmt = "<HHBH" if ext_header_ver < 8 else "<IHBH"
        ext_hdr = struct.pack(freq_fmt, 1850, 123, channel_type, len(rrc_body))
        return prefix + ext_hdr + rrc_body

    def test_lte_rrc_non_v9_bled_pdu_ids_emit_zero_packets_and_warn(self):
        dumper, buf = self._make_pcap_dumper()
        bled_cases = [
            (2, range(9, 16)),
            (14, range(10, 16)),
            (19, range(12, 16)),
            (26, range(12, 16)),
        ]

        for ext_header_ver, pdu_ids in bled_cases:
            for pdu_id in pdu_ids:
                with self.subTest(ext_header_ver=ext_header_ver, pdu_id=pdu_id):
                    payload = self._build_lte_rrc_ota_payload(ext_header_ver, pdu_id)
                    with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
                        dumper.on_log(
                            self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C,
                            payload,
                            b"",
                            1.0,
                        )
                        self.assertEqual(mock_warn.call_count, 1)
                        self.assertIn("Unknown log type", mock_warn.call_args[0][0])

        self.assertEqual(_parse_pcap_gsmtap_packets(buf.getvalue()), [])

    def test_lte_rrc_v9_channels_map_to_expected_subtypes_and_direction(self):
        dumper, buf = self._make_pcap_dumper()
        expected = [
            (self.log_types.LTE_BCCH_BCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message, 0x0000),
            (self.log_types.LTE_BCCH_DL_SCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message, 0x0000),
            (self.log_types.LTE_MCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_MCCH_Message, 0x0000),
            (self.log_types.LTE_PCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_PCCH_Message, 0x0000),
            (self.log_types.LTE_DL_CCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_DL_CCCH_Message, 0x0000),
            (self.log_types.LTE_DL_DCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_DL_DCCH_Message, 0x0000),
            (self.log_types.LTE_UL_CCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_UL_CCCH_Message, 0x4000),
            (self.log_types.LTE_UL_DCCH_v9, self.gsmtap.GSMTAP_LTE_RRC_SUB_UL_DCCH_Message, 0x4000),
        ]

        for ext_header_ver in (9, 12):
            for pdu_id, _sub_type, _arfcn in expected:
                payload = self._build_lte_rrc_ota_payload(ext_header_ver, pdu_id, b"\x01\x02")
                dumper.on_log(self.log_types.LOG_LTE_RRC_OTA_MSG_LOG_C, payload, b"", 1.0)

        pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
        self.assertEqual(len(pkts), len(expected) * 2)
        for idx, (_pdu_id, sub_type, arfcn) in enumerate(expected * 2):
            self.assertEqual(pkts[idx]["protocol"], self.gsmtap.GSMTAP_TYPE_LTE_RRC)
            self.assertEqual(pkts[idx]["sub_type"], sub_type)
            self.assertEqual(pkts[idx]["arfcn"], arfcn)
            self.assertEqual(pkts[idx]["payload"], b"\x01\x02")

    def test_lte_nas_updates_current_rat_to_4g_and_suppresses_0x713a(self):
        dumper, buf = self._make_pcap_dumper(decrypt_nas=True)

        # 1) Start in 2G via a GSM RR signaling frame
        gsm_rr_payload = struct.pack("<BBB", 0x01, 0x00, 2) + b"\x06\x1b"
        dumper.on_log(self.log_types.LOG_GSM_RR_SIGNALING_MESSAGE_C, gsm_rr_payload, b"", 1.0)
        self.assertEqual(dumper.current_rat, "2g")

        # 2) Truncated LTE NAS frame must not switch current_rat before validation
        with mock.patch.object(self.pcap_mod, "warning") as mock_warn:
            dumper.on_log(
                self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
                b"\x01\x02",
                b"",
                2.0,
            )
            self.assertEqual(mock_warn.call_count, 1)
        self.assertEqual(dumper.current_rat, "2g")

        # 3) Valid LTE NAS frame switches current_rat to '4g'
        nas_body = b"\x07\x42\x01\x02"
        lte_nas_payload = struct.pack("<BBBB", 1, 10, 0, 0) + nas_body
        dumper.on_log(
            self.log_types.LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
            lte_nas_payload,
            b"",
            3.0,
        )
        self.assertEqual(dumper.current_rat, "4g")

        # 4) Subsequent 0x713a UMTS NAS frame is suppressed (not emitted as GSM A-bis)
        umts_nas_payload = struct.pack("<BI", 0, 3) + b"\x05\x08\x02"
        dumper.on_log(
            self.log_types.LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,
            umts_nas_payload,
            b"",
            4.0,
        )

        pkts = _parse_pcap_gsmtap_packets(buf.getvalue())
        # Only the 2G GSM RR frame and the 4G LTE NAS frame should be emitted
        self.assertEqual(len(pkts), 2)
        self.assertEqual(pkts[0]["protocol"], self.gsmtap.GSMTAP_TYPE_ABIS)
        self.assertEqual(pkts[1]["protocol"], self.gsmtap.GSMTAP_TYPE_LTE_NAS)
        self.assertEqual(pkts[1]["sub_type"], self.gsmtap.GSMTAP_LTE_NAS_PLAIN)
        self.assertEqual(pkts[1]["payload"], nas_body)


class TestQcsuperSharedFrameParsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.parsers = importlib.import_module("qcsuper.protocol.frame_parsers")
        cls.log_types = importlib.import_module("qcsuper.protocol.log_types")
        cls.decoded_sibs_mod = importlib.import_module(
            "qcsuper.modules.decoded_sibs_dump"
        )
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def test_parse_wcdma_signalling_message_normal_explicit_ignored_and_truncated(self):
        body = b"\xde\xad\xbe\xef"

        # Standard channel without explicit ARFCN/PSC
        raw_std = struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_DCCH, 3, len(body)) + body + b"\x00\x00"
        frame = self.parsers.parse_wcdma_signalling_message(raw_std)
        self.assertEqual(frame.channel_type, self.log_types.RRCLOG_SIG_DL_DCCH)
        self.assertEqual(frame.radio_bearer, 3)
        self.assertEqual(frame.length, len(body))
        self.assertFalse(frame.is_uplink)
        self.assertFalse(frame.has_explicit_arfcn_psc)
        self.assertIsNone(frame.arfcn)
        self.assertIsNone(frame.psc)
        self.assertEqual(frame.payload, body)

        # Explicit ARFCN/PSC on uplink UL_CCCH (0x80) and UL_DCCH (0x81)
        for ch in (self.log_types.RRCLOG_SIG_UL_CCCH, self.log_types.RRCLOG_SIG_UL_DCCH):
            raw_ul = (
                struct.pack("<BBH", 0x80 | ch, 1, len(body))
                + struct.pack("<HH", 10700, 321)
                + body
                + b"\xff"
            )
            f_ul = self.parsers.parse_wcdma_signalling_message(raw_ul)
            self.assertEqual(f_ul.channel_type, ch)
            self.assertTrue(f_ul.is_uplink)
            self.assertTrue(f_ul.has_explicit_arfcn_psc)
            self.assertEqual(f_ul.arfcn, 10700)
            self.assertEqual(f_ul.psc, 321)
            self.assertEqual(f_ul.payload, body)

        # Ignored channels return None (both raw and post-strip)
        for ignored_ch in (254, 255, 0x89, 0xF0, self.log_types.RRCLOG_EXTENSION_SIB, self.log_types.RRCLOG_SIB_CONTAINER):
            self.assertIsNone(
                self.parsers.parse_wcdma_signalling_message(struct.pack("<BBH", ignored_ch, 0, 0))
            )
        # 0x80 | RRCLOG_SIB_CONTAINER with 4-byte ARFCN/PSC header returns None
        self.assertIsNone(
            self.parsers.parse_wcdma_signalling_message(
                struct.pack("<BBH", 0x80 | self.log_types.RRCLOG_SIB_CONTAINER, 0, 0) + b"\x00" * 4
            )
        )

        # Truncated cases raise FrameParseError (never struct.error)
        for bad in (
            b"",
            b"\x00\x01\x02",
            struct.pack("<BBH", 0x80, 0, 4) + b"\x01\x02",
            struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 0, 5) + b"\x01\x02",
        ):
            with self.assertRaises(self.parsers.FrameParseError):
                self.parsers.parse_wcdma_signalling_message(bad)

    def test_parse_gsm_rr_signalling_message_direction_l2_strip_and_bounds(self):
        # Downlink SDCCH (0x80 bit set => is_uplink=False) with trailing padding
        raw_dl = struct.pack("<BBB", 0x80 | self.log_types.SDCCH, 0x15, 3) + b"\x06\x1b\x01\x99\x88"
        frame_dl = self.parsers.parse_gsm_rr_signalling_message(raw_dl)
        self.assertEqual(frame_dl.raw_channel_type, 0x80 | self.log_types.SDCCH)
        self.assertEqual(frame_dl.channel_type, self.log_types.SDCCH)
        self.assertEqual(frame_dl.message_type, 0x15)
        self.assertFalse(frame_dl.is_uplink)
        self.assertEqual(frame_dl.payload, b"\x06\x1b\x01")

        # Uplink BCCH strips 1-byte L2 pseudo-length
        raw_bcch = struct.pack("<BBB", self.log_types.BCCH, 0x00, 3) + b"\x05\x06\x1b\xaa"
        frame_bcch = self.parsers.parse_gsm_rr_signalling_message(raw_bcch)
        self.assertTrue(frame_bcch.is_uplink)
        self.assertEqual(frame_bcch.channel_type, self.log_types.BCCH)
        self.assertEqual(frame_bcch.payload, b"\x06\x1b")

        # Truncated header, declared length, and short BCCH/CCCH (<2 bytes) raise FrameParseError
        for bad in (
            b"\x01\x02",
            struct.pack("<BBB", self.log_types.SDCCH, 0, 5) + b"\x01\x02",
            struct.pack("<BBB", self.log_types.BCCH, 0, 1) + b"\x05",
            struct.pack("<BBB", self.log_types.CCCH, 0, 0),
        ):
            with self.assertRaises(self.parsers.FrameParseError):
                self.parsers.parse_gsm_rr_signalling_message(bad)

    def test_parse_gprs_mac_signalling_message_direction_ignored_and_bounds(self):
        # Ignored PACKET_CHANNEL_REQUEST and channel 255
        self.assertIsNone(
            self.parsers.parse_gprs_mac_signalling_message(
                struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, self.log_types.PACKET_CHANNEL_REQUEST, 0)
            )
        )
        self.assertIsNone(
            self.parsers.parse_gprs_mac_signalling_message(struct.pack("<BBB", 255, 1, 2) + b"\x01\x02")
        )

        # Valid UL and DL PACCH with trailing padding
        ul_raw = struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, 0x02, 2) + b"\x11\x22\x33"
        ul_frame = self.parsers.parse_gprs_mac_signalling_message(ul_raw)
        self.assertTrue(ul_frame.is_uplink)
        self.assertEqual(ul_frame.payload, b"\x11\x22")

        dl_raw = struct.pack("<BBB", self.log_types.DL_PACCH_CHANNEL, 0x02, 2) + b"\xaa\xbb"
        dl_frame = self.parsers.parse_gprs_mac_signalling_message(dl_raw)
        self.assertFalse(dl_frame.is_uplink)
        self.assertEqual(dl_frame.payload, b"\xaa\xbb")

        # Truncated header/payload
        for bad in (b"\x04\x01", struct.pack("<BBB", self.log_types.UL_PACCH_CHANNEL, 0x01, 4) + b"\x01"):
            with self.assertRaises(self.parsers.FrameParseError):
                self.parsers.parse_gprs_mac_signalling_message(bad)

    def test_parse_lte_rrc_ota_message_versions_sib_mask_nbiot_and_bounds(self):
        body = b"\x10\x20\x30\x40\x50\x60"

        # v14 without SIB mask + 4 bytes trailing padding must not falsely shift SIB mask
        v14_padded = (
            struct.pack("<BBBBH", 14, 10, 0, 1, 100)
            + struct.pack("<IHBH", 1850, 123, self.log_types.LTE_DL_DCCH_v14, len(body))
            + body
            + b"\x00\x00\x00\x00"
        )
        f14 = self.parsers.parse_lte_rrc_ota_message(v14_padded)
        self.assertEqual(f14.ext_header_ver, 14)
        self.assertIsNone(f14.nc_rrc_rel)
        self.assertFalse(f14.has_sib_mask)
        self.assertIsNone(f14.sib_mask)
        self.assertEqual(f14.freq, 1850)
        self.assertEqual(f14.sfn, 123)
        self.assertEqual(f14.channel_type, self.log_types.LTE_DL_DCCH_v14)
        self.assertEqual(f14.payload, body)

        # v25 with 8-byte base header and 4-byte SIB mask
        v25_sib = (
            struct.pack("<BBBHBH", 25, 15, 0, 7, 2, 200)
            + struct.pack("<IHBIH", 6300, 456, self.log_types.LTE_BCCH_DL_SCH_v14, 0x00000003, len(body))
            + body
        )
        f25 = self.parsers.parse_lte_rrc_ota_message(v25_sib)
        self.assertEqual(f25.ext_header_ver, 25)
        self.assertEqual(f25.nc_rrc_rel, 7)
        self.assertTrue(f25.has_sib_mask)
        self.assertEqual(f25.sib_mask, 0x00000003)
        self.assertEqual(f25.payload, body)

        # NB-IoT channel normalization (LTE_UL_DCCH_NB + 1 -> LTE_UL_DCCH_NB + 1 - 9)
        nb_ch = self.log_types.LTE_UL_DCCH_NB + 2
        nb_raw = (
            struct.pack("<BBBBH", 14, 13, 0, 1, 50)
            + struct.pack("<IHBH", 1850, 10, nb_ch, 2)
            + b"\xaa\xbb"
        )
        f_nb = self.parsers.parse_lte_rrc_ota_message(nb_raw)
        self.assertEqual(f_nb.channel_type, nb_ch - 9)
        self.assertEqual(f_nb.payload, b"\xaa\xbb")

        # Ignored channels 254 / 255 return None
        for ignored_ch in (254, 255):
            raw_ign = (
                struct.pack("<BBBBH", 8, 10, 0, 1, 1)
                + struct.pack("<IHBH", 1850, 0, ignored_ch, 2)
                + b"\x00\x00"
            )
            self.assertIsNone(self.parsers.parse_lte_rrc_ota_message(raw_ign))

        # Truncated cases raise FrameParseError
        for bad in (
            b"\x08\x01\x02",
            struct.pack("<BBBBH", 25, 0, 0, 0, 1),
            struct.pack("<BBBBH", 8, 0, 0, 0, 1) + b"\x00" * 4,
            struct.pack("<BBBBH", 8, 0, 0, 0, 1)
            + struct.pack("<IHBH", 1850, 0, self.log_types.LTE_DL_DCCH_v0, 20)
            + b"\x01\x02",
        ):
            with self.assertRaises(self.parsers.FrameParseError):
                self.parsers.parse_lte_rrc_ota_message(bad)

    def test_parse_umts_nas_ota_message_slices_and_validates(self):
        raw = struct.pack("<BI", 1, 3) + b"\x05\x08\x02\xde\xad"
        frame = self.parsers.parse_umts_nas_ota_message(raw)
        self.assertTrue(frame.is_uplink)
        self.assertEqual(frame.length, 3)
        self.assertEqual(frame.payload, b"\x05\x08\x02")

        for bad in (b"\x01\x00\x00", struct.pack("<BI", 0, 10) + b"\x01\x02"):
            with self.assertRaises(self.parsers.FrameParseError):
                self.parsers.parse_umts_nas_ota_message(bad)

    def test_pcap_and_sib_dumpers_share_single_wcdma_parser_function(self):
        self.assertIs(
            self.pcap_mod.parse_wcdma_signalling_message,
            self.parsers.parse_wcdma_signalling_message,
        )
        self.assertIs(
            self.decoded_sibs_mod.parse_wcdma_signalling_message,
            self.parsers.parse_wcdma_signalling_message,
        )


if __name__ == "__main__":
    unittest.main()
