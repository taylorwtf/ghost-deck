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

    def setUp(self):
        self.decoded_sibs_mod.bearer_to_sib_type_to_sib.clear()
        self.decoded_sibs_mod.bearer_to_sib_schedule_to_sib_type.clear()

    def _make_pcap_dumper(self, reassemble_sibs=False, decrypt_nas=False):
        buf = _MemoryFile()
        with mock.patch.dict(os.environ, {"DONT_INSTALL_WIRESHARK_PLUGIN": "1"}):
            dumper = self.pcap_mod.PcapDumper(
                diag_input=mock.MagicMock(),
                pcap_file=buf,
                reassemble_sibs=reassemble_sibs,
                decrypt_nas=decrypt_nas,
                include_ip_traffic=False,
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
            self.decoded_sibs_mod.bearer_to_sib_type_to_sib.clear()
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


if __name__ == "__main__":
    unittest.main()
