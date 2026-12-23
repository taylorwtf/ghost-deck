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

    # --- Combined BCH segment wire order, segCount default, and WCDMA filtering ---

    def test_combined_bch_segments_decode_in_wire_order_for_matching_sib_types(self):
        complete_list_11 = [
            {
                "sib-Type": "systemInformationBlockType3",
                "sib-Data-variable": (0xA0 + i, 8),
            }
            for i in range(11)
        ]

        scripted_rrc = {
            # Scenario 1: lastAndFirst with matching sib-Type (SIB1)
            b"LAF_0": {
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
            b"LAF_1": {
                "message": {
                    "sfn-Prime": 12,
                    "payload": (
                        "lastAndFirst",
                        {
                            # Intentionally placed before lastSegmentShort in dict order
                            "firstSegment": {
                                "sib-Type": "systemInformationBlockType1",
                                "sib-Data-fixed": (0xCC, 8),
                            },
                            "lastSegmentShort": {
                                "sib-Type": "systemInformationBlockType1",
                                "segmentIndex": 1,
                                "sib-Data-variable": (0xBB, 8),
                            },
                        },
                    ),
                }
            },
            b"LAF_2": {
                "message": {
                    "sfn-Prime": 14,
                    "payload": (
                        "lastSegmentShort",
                        {
                            "sib-Type": "systemInformationBlockType1",
                            "segmentIndex": 1,
                            "sib-Data-variable": (0xDD, 8),
                        },
                    ),
                }
            },
            # Scenario 2: lastAndComplete with matching sib-Type and 11 completeSIB-List items
            b"LAC_0": {
                "message": {
                    "sfn-Prime": 20,
                    "payload": (
                        "firstSegment",
                        {
                            "sib-Type": "systemInformationBlockType3",
                            "sib-Data-fixed": (0x11, 8),
                        },
                    ),
                }
            },
            b"LAC_1": {
                "message": {
                    "sfn-Prime": 22,
                    "payload": (
                        "lastAndComplete",
                        {
                            "completeSIB-List": complete_list_11,
                            "lastSegmentShort": {
                                "sib-Type": "systemInformationBlockType3",
                                "segmentIndex": 1,
                                "sib-Data-variable": (0x22, 8),
                            },
                        },
                    ),
                }
            },
            # Scenario 3: lastAndCompleteAndFirst with matching sib-Type (SIB5)
            b"LACF_0": {
                "message": {
                    "sfn-Prime": 30,
                    "payload": (
                        "firstSegment",
                        {
                            "sib-Type": "systemInformationBlockType5",
                            "sib-Data-fixed": (0x31, 8),
                        },
                    ),
                }
            },
            b"LACF_1": {
                "message": {
                    "sfn-Prime": 32,
                    "payload": (
                        "lastAndCompleteAndFirst",
                        {
                            "firstSegment": {
                                "sib-Type": "systemInformationBlockType5",
                                "sib-Data-fixed": (0x51, 8),
                            },
                            "completeSIB-List": [
                                {
                                    "sib-Type": "systemInformationBlockType5",
                                    "sib-Data-variable": (0x41, 8),
                                },
                                {
                                    "sib-Type": "systemInformationBlockType5",
                                    "sib-Data-variable": (0x42, 8),
                                },
                            ],
                            "lastSegmentShort": {
                                "sib-Type": "systemInformationBlockType5",
                                "segmentIndex": 1,
                                "sib-Data-variable": (0x32, 8),
                            },
                        },
                    ),
                }
            },
            b"LACF_2": {
                "message": {
                    "sfn-Prime": 34,
                    "payload": (
                        "lastSegmentShort",
                        {
                            "sib-Type": "systemInformationBlockType5",
                            "segmentIndex": 1,
                            "sib-Data-variable": (0x52, 8),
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

        decoded = []
        errors = []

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
                    "systemInformationBlockType1": _FakeSimpleSib(),
                    "systemInformationBlockType3": _FakeSimpleSib(),
                    "systemInformationBlockType5": _FakeSimpleSib(),
                },
            ),
        ):
            dumper = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda sib_type, sib_dict, sib_bytes, sfn, ts: decoded.append(
                    (sib_type, sib_bytes, sfn)
                ),
                on_sib_decoding_error=errors.append,
            )

            # 1) lastAndFirst
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LAF_0"), b"", 1.0)
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LAF_1"), b"", 2.0)
            self.assertEqual(errors, [])
            self.assertEqual(decoded, [("systemInformationBlockType1", b"\xaa\xbb", 12)])
            pending_sib1 = dumper.bearer_to_sib_type_to_sib[1]["systemInformationBlockType1"]
            self.assertEqual(len(pending_sib1.segment_bitstrings), 1)
            self.assertEqual(pending_sib1.first_sfn, 12)
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LAF_2"), b"", 3.0)
            self.assertEqual(errors, [])
            self.assertEqual(
                decoded,
                [
                    ("systemInformationBlockType1", b"\xaa\xbb", 12),
                    ("systemInformationBlockType1", b"\xcc\xdd", 14),
                ],
            )

            # 2) lastAndComplete (including 11-item completeSIB-List sequence order)
            decoded.clear()
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LAC_0"), b"", 4.0)
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LAC_1"), b"", 5.0)
            self.assertEqual(errors, [])
            expected_lac = [("systemInformationBlockType3", b"\x11\x22", 22)] + [
                ("systemInformationBlockType3", bytes([0xA0 + i]), 22) for i in range(11)
            ]
            self.assertEqual(decoded, expected_lac)

            # 3) lastAndCompleteAndFirst
            decoded.clear()
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LACF_0"), b"", 6.0)
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LACF_1"), b"", 7.0)
            self.assertEqual(errors, [])
            self.assertEqual(
                decoded,
                [
                    ("systemInformationBlockType5", b"\x31\x32", 32),
                    ("systemInformationBlockType5", b"\x41", 32),
                    ("systemInformationBlockType5", b"\x42", 32),
                ],
            )
            pending_sib5 = dumper.bearer_to_sib_type_to_sib[1]["systemInformationBlockType5"]
            self.assertEqual(len(pending_sib5.segment_bitstrings), 1)
            self.assertEqual(pending_sib5.first_sfn, 32)
            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"LACF_2"), b"", 8.0)
            self.assertEqual(errors, [])
            self.assertEqual(
                decoded[-1],
                ("systemInformationBlockType5", b"\x51\x52", 34),
            )

    def test_extension_sib_schedule_defaults_missing_segcount_to_one(self):
        scripted_rrc = {
            b"MIB": {
                "message": {
                    "sfn-Prime": 16,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "masterInformationBlock",
                            "sib-Data-fixed": (0x01, 8),
                        },
                    ),
                }
            },
            b"EXT_11BIS": {
                "message": {
                    "sfn-Prime": 32,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "extensionType",
                            "sib-Data-fixed": (0x77, 8),
                        },
                    ),
                }
            },
            b"SB1": {
                "message": {
                    "sfn-Prime": 40,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "schedulingBlock1",
                            "sib-Data-fixed": (0x02, 8),
                        },
                    ),
                }
            },
            b"EXT_19": {
                "message": {
                    "sfn-Prime": 68,
                    "payload": (
                        "completeSIB",
                        {
                            "sib-Type": "extensionType",
                            "sib-Data-fixed": (0x88, 8),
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

        class _FakeMibNoSegCount:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {
                    "v690NonCriticalExtensions": {
                        "v6b0NonCriticalExtensions": {
                            "masterInformationBlock-v6b0ext": {
                                "extSIBTypeInfoSchedulingInfo-List": [
                                    {
                                        "extensionSIB-Type": ("systemInfoType11bis", None),
                                        "schedulingInfo": {
                                            "scheduling": {
                                                # segCount intentionally omitted (ASN.1 DEFAULT 1)
                                                "sib-Pos": ("rep64", 0),
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    }
                }

        class _FakeSb1NoSegCount:
            def from_uper(self, data):
                self._data = data

            def __call__(self):
                return {
                    "v6b0NonCriticalExtensions": {
                        "v860NonCriticalExtensions": {
                            "sysInfoTypeSB1-v860ext": {
                                "extSIBTypeInfoSchedulingInfo-List": [
                                    {
                                        "extensionSIB-Type2": ("systemInfoType19", None),
                                        "schedulingInfo": {
                                            "scheduling": {
                                                # segCount intentionally omitted (ASN.1 DEFAULT 1)
                                                "sib-Pos": ("rep128", 4),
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
                struct.pack("<BBH", self.log_types.RRCLOG_SIG_DL_BCCH_BCH, 2, len(tag))
                + tag
            )

        decoded = []
        errors = []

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
                    "masterInformationBlock": _FakeMibNoSegCount(),
                    "schedulingBlock1": _FakeSb1NoSegCount(),
                    "systemInfoType11bis": _FakeSimpleSib(),
                    "systemInfoType19": _FakeSimpleSib(),
                },
            ),
        ):
            dumper = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda sib_type, sib_dict, sib_bytes, sfn, ts: decoded.append(
                    (sib_type, sib_bytes, sfn)
                ),
                on_sib_decoding_error=errors.append,
            )

            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"MIB"), b"", 1.0)
            self.assertEqual(
                dumper.bearer_to_sib_schedule_to_sib_type[2][
                    self.decoded_sibs_mod.SIBSchedule(32, 0, 1)
                ],
                "systemInfoType11bis",
            )
            dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT_11BIS"), b"", 2.0
            )

            dumper.on_log(self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"SB1"), b"", 3.0)
            self.assertEqual(
                dumper.bearer_to_sib_schedule_to_sib_type[2][
                    self.decoded_sibs_mod.SIBSchedule(64, 4, 1)
                ],
                "systemInfoType19",
            )
            dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, _wcdma_bch(b"EXT_19"), b"", 4.0
            )

        self.assertEqual(errors, [])
        self.assertEqual(
            decoded,
            [
                ("masterInformationBlock", b"\x01", 16),
                ("systemInfoType11bis", b"\x77", 32),
                ("schedulingBlock1", b"\x02", 40),
                ("systemInfoType19", b"\x88", 68),
            ],
        )

    def test_wcdma_non_bch_channels_skip_without_warning_or_uper_decode(self):
        non_bch_channels = (
            self.log_types.RRCLOG_SIG_UL_CCCH,
            self.log_types.RRCLOG_SIG_UL_DCCH,
            self.log_types.RRCLOG_SIG_DL_CCCH,
            self.log_types.RRCLOG_SIG_DL_DCCH,
            self.log_types.RRCLOG_SIG_DL_BCCH_FACH,
            self.log_types.RRCLOG_SIG_DL_PCCH,
            self.log_types.RRCLOG_SIG_DL_MCCH,
            self.log_types.RRCLOG_SIG_DL_MSCH,
        )

        class _SpyRrc:
            def __init__(self):
                self.calls = 0

            def from_uper(self, data):
                self.calls += 1

            def __call__(self):
                return {"message": None}

        spy_rrc = _SpyRrc()
        errors = []
        decoded = []

        rrc_defs = self.decoded_sibs_mod.RRC3G.Class_definitions
        with (
            mock.patch.object(rrc_defs, "UL_CCCH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "UL_DCCH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "DL_CCCH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "DL_DCCH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "BCCH_BCH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "BCCH_FACH_Message", spy_rrc, create=True),
            mock.patch.object(rrc_defs, "PCCH_Message", spy_rrc, create=True),
            mock.patch.object(self.decoded_sibs_mod, "warning") as mock_warn,
        ):
            dumper = self.decoded_sibs_mod.DecodedSibsDumper(
                mock.MagicMock(),
                on_decoded_sib=lambda *args: decoded.append(args),
                on_sib_decoding_error=errors.append,
            )

            body = b"\x01\x02\x03\x04"
            arfcn_psc = struct.pack("<HH", 10700, 123)

            for ch in non_bch_channels:
                plain_payload = struct.pack("<BBH", ch, 0, len(body)) + body
                dumper.on_log(
                    self.log_types.WCDMA_SIGNALLING_MESSAGE, plain_payload, b"", 1.0
                )
                ext_payload = (
                    struct.pack("<BBH", 0x80 | ch, 0, len(body)) + arfcn_psc + body
                )
                dumper.on_log(
                    self.log_types.WCDMA_SIGNALLING_MESSAGE, ext_payload, b"", 2.0
                )

            self.assertEqual(mock_warn.call_count, 0)
            self.assertEqual(spy_rrc.calls, 0)
            self.assertEqual(errors, [])
            self.assertEqual(decoded, [])

            # Unknown channel IDs must still log a warning without calling from_uper
            unknown_plain = struct.pack("<BBH", 11, 0, len(body)) + body
            unknown_ext = struct.pack("<BBH", 0x80 | 42, 0, len(body)) + arfcn_psc + body
            dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, unknown_plain, b"", 3.0
            )
            dumper.on_log(
                self.log_types.WCDMA_SIGNALLING_MESSAGE, unknown_ext, b"", 4.0
            )

            self.assertEqual(mock_warn.call_count, 2)
            self.assertIn("11", mock_warn.call_args_list[0][0][0])
            self.assertIn("42", mock_warn.call_args_list[1][0][0])
            self.assertEqual(spy_rrc.calls, 0)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
