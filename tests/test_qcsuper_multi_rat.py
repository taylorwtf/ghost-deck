#!/usr/bin/env python3
"""Zero-mock binary regression tests for QCSuper DIAG frame validation and multi-RAT context."""

import io
import os
import struct
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")
sys.path.insert(0, QCSUPER_SRC)
os.environ["DONT_INSTALL_WIRESHARK_PLUGIN"] = "1"

from pycrate_asn1dir import RRC3G  # noqa: E402
from qcsuper.inputs._base_input import BaseInput  # noqa: E402
from qcsuper.modules import decoded_sibs_dump  # noqa: E402
from qcsuper.modules.decoded_sibs_dump import (  # noqa: E402
    DecodedSibsDumper,
    SIB,
)
from qcsuper.modules.pcap_dump import PcapDumper  # noqa: E402
from qcsuper.protocol.frame_validator import (  # noqa: E402
    MAX_MULTI_RADIO_DEPTH,
    validate_and_parse_signalling_log,
    validate_diag_log_f,
    validate_multi_radio_cmd,
    validate_unframed_diag_packet,
)
from qcsuper.protocol.gsmtap import (  # noqa: E402
    GSMTAP_CHANNEL_SDCCH,
    GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    GSMTAP_RRC_SUB_BCCH_BCH_Message,
    GSMTAP_RRC_SUB_MasterInformationBlock,
    GSMTAP_TYPE_ABIS,
    GSMTAP_TYPE_LTE_RRC,
    GSMTAP_TYPE_UMTS_RRC,
)
from qcsuper.protocol.log_types import (  # noqa: E402
    DCCH,
    LOG_GPRS_MAC_SIGNALLING_MESSAGE_C,
    LOG_GSM_RR_SIGNALING_MESSAGE_C,
    LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
    LOG_LTE_RRC_OTA_MSG_LOG_C,
    LOG_NR_RRC_OTA_MSG_LOG_C,
    LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,
    LTE_DL_CCCH_v14,
    LTE_DL_CCCH_v19,
    LTE_DL_DCCH_v14,
    LTE_DL_DCCH_v19,
    RRCLOG_SIG_DL_BCCH_BCH,
    WCDMA_SIGNALLING_MESSAGE,
)
from qcsuper.protocol.messages import (  # noqa: E402
    DIAG_LOG_F,
    DIAG_MULTI_RADIO_CMD_F,
)


class _InMemoryPcapFile(io.BytesIO):
    """In-memory file-like object compatible with PcapDumper."""

    appending_to_file = False

    def close(self):
        # Keep buffer readable for assertions after PcapDumper.__del__
        pass


def _parse_pcap_gsmtap_packets(pcap_bytes):
    """Parse raw PCAP bytes and return list of (gsmtap_type, gsmtap_subtype, payload)."""
    # Global PCAP header is 24 bytes
    offset = 24
    records = []
    while offset < len(pcap_bytes):
        _ts_sec, _ts_usec, incl_len, _orig_len = struct.unpack_from(
            "<IIII", pcap_bytes, offset
        )
        offset += 16
        ip_pkt = pcap_bytes[offset : offset + incl_len]
        offset += incl_len
        # IPv4 header (20 bytes) + UDP header (8 bytes) + GSMTAP header (16 bytes)
        gsmtap_hdr = ip_pkt[28:44]
        _ver, _hdr_len, gsmtap_type = struct.unpack_from(">BBB", gsmtap_hdr, 0)
        gsmtap_subtype = gsmtap_hdr[12]
        payload = ip_pkt[44:]
        records.append((gsmtap_type, gsmtap_subtype, payload))
    return records


def _build_diag_log_f(log_type, log_payload, log_time=0):
    """Build a real binary DIAG_LOG_F (0x10) unframed DIAG packet."""
    inner_len = 12 + len(log_payload)
    inner_hdr = struct.pack("<HHQ", inner_len, log_type, log_time)
    outer_hdr = struct.pack("<BH", 0, inner_len)
    return bytes([DIAG_LOG_F]) + outer_hdr + inner_hdr + log_payload


def _build_multi_radio(sub_id, inner_packet, version=1, proc_id=0):
    """Build a real binary DIAG_MULTI_RADIO_CMD_F (0x98) wrapper packet."""
    hdr = struct.pack("<BHI", version, proc_id, sub_id)
    return bytes([DIAG_MULTI_RADIO_CMD_F]) + hdr + inner_packet


def _build_lte_rrc_ota(
    ext_header_ver,
    channel_type,
    rrc_payload,
    trailing_padding=b"",
    with_sib_mask=False,
    sib_mask=0,
):
    """Build a real binary 0xB0C0 LOG_LTE_RRC_OTA_MSG_LOG_C payload."""
    if ext_header_ver >= 25:
        base_hdr = struct.pack("<BBBHBH", ext_header_ver, 15, 0, 0, 1, 100)
    else:
        base_hdr = struct.pack("<BBBBH", ext_header_ver, 12, 0, 1, 100)

    freq_type = "H" if ext_header_ver < 8 else "I"
    if with_sib_mask:
        ext_hdr = struct.pack(
            "<" + freq_type + "HBIH",
            1850,
            100,
            channel_type,
            sib_mask,
            len(rrc_payload),
        )
    else:
        ext_hdr = struct.pack(
            "<" + freq_type + "HBH",
            1850,
            100,
            channel_type,
            len(rrc_payload),
        )
    return base_hdr + ext_hdr + rrc_payload + trailing_padding


def _encode_wcdma_mib_bytes(mcc=(2, 0, 8), mnc=(0, 1)):
    """Encode a real 3GPP TS 25.331 MasterInformationBlock via pycrate UPER."""
    mib = RRC3G.InformationElements.MasterInformationBlock
    mib.set_val(
        {
            "mib-ValueTag": 1,
            "plmn-Type": (
                "gsm-MAP",
                {"plmn-Identity": {"mcc": list(mcc), "mnc": list(mnc)}},
            ),
            "sibSb-ReferenceList": [
                {
                    "sibSb-Type": ("sysInfoType1", 1),
                    "scheduling": {
                        "scheduling": {
                            "segCount": 1,
                            "sib-Pos": ("rep16", 1),
                        }
                    },
                }
            ],
        }
    )
    return mib.to_uper()


def _encode_wcdma_bch_complete_mib(sfn_prime=10, mcc=(2, 0, 8), mnc=(0, 1)):
    """Encode a real UPER BCCH_BCH_Message carrying a complete MIB."""
    mib_bytes = _encode_wcdma_mib_bytes(mcc=mcc, mnc=mnc)
    total_bits = len(mib_bytes) * 8
    padded_int = int.from_bytes(mib_bytes, "big") << (226 - total_bits)
    bch = RRC3G.Class_definitions.BCCH_BCH_Message
    bch.set_val(
        {
            "message": {
                "sfn-Prime": sfn_prime,
                "payload": (
                    "completeSIB",
                    {
                        "sib-Type": "masterInformationBlock",
                        "sib-Data-fixed": (padded_int, 226),
                    },
                ),
            }
        }
    )
    return bch.to_uper()


def _encode_wcdma_bch_segment(
    sfn_prime, seg_kind, sib_type, data_int, bitlen, seg_index=None
):
    """Encode a real UPER BCCH_BCH_Message carrying a first/subsequent/lastSegmentShort."""
    bch = RRC3G.Class_definitions.BCCH_BCH_Message
    if seg_kind == "firstSegment":
        seg_val = {
            "sib-Type": sib_type,
            "seg-Count": 2,
            "sib-Data-fixed": (data_int, bitlen),
        }
    elif seg_kind == "lastSegmentShort":
        seg_val = {
            "sib-Type": sib_type,
            "segmentIndex": seg_index,
            "sib-Data-variable": (data_int, bitlen),
        }
    else:
        raise ValueError(f"Unsupported seg_kind: {seg_kind}")

    bch.set_val(
        {
            "message": {
                "sfn-Prime": sfn_prime,
                "payload": (seg_kind, seg_val),
            }
        }
    )
    return bch.to_uper()


class TestDiagFrameValidatorAndBaseInput(unittest.TestCase):
    """Verify BaseInput bounds guards, recursion limits, sub_id propagation, and legacy compat."""

    def test_empty_and_truncated_diag_packets_dropped_safely(self):
        base = BaseInput()
        received = []

        class Recorder:
            def on_log(self, log_type, log_payload, log_header, timestamp=0, sub_id=0):
                received.append((log_type, log_payload, sub_id))

        base.modules.append(Recorder())

        # Empty packet
        base.dispatch_received_diag_packet(b"")
        # Truncated DIAG_LOG_F: len(payload) < 3
        base.dispatch_received_diag_packet(bytes([DIAG_LOG_F]))
        base.dispatch_received_diag_packet(bytes([DIAG_LOG_F, 0x00, 0x01]))
        # Truncated DIAG_LOG_F: len(inner_log_packet) < 12
        base.dispatch_received_diag_packet(
            bytes([DIAG_LOG_F, 0x00, 0x05, 0x00]) + b"\x00" * 11
        )
        # Truncated DIAG_MULTI_RADIO_CMD_F: len(payload) < 8
        for payload_len in range(0, 8):
            base.dispatch_received_diag_packet(
                bytes([DIAG_MULTI_RADIO_CMD_F]) + b"\x01" * payload_len
            )

        self.assertEqual(received, [])

    def test_deeply_nested_multi_radio_cmd_dropped_at_depth_limit(self):
        base = BaseInput()
        received = []

        class Recorder:
            def on_log(self, log_type, log_payload, log_header, timestamp=0, sub_id=0):
                received.append((log_type, sub_id))

        base.modules.append(Recorder())

        # Build valid inner DIAG_LOG_F for an arbitrary non-signalling log
        pkt = _build_diag_log_f(0x1234, b"\x01\x02\x03\x04")

        # Nesting == MAX_MULTI_RADIO_DEPTH should succeed
        ok_pkt = pkt
        for i in range(MAX_MULTI_RADIO_DEPTH):
            ok_pkt = _build_multi_radio(sub_id=i + 1, inner_packet=ok_pkt)
        base.dispatch_received_diag_packet(ok_pkt)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0], (0x1234, 1))

        # Nesting == MAX_MULTI_RADIO_DEPTH + 1 must be dropped without RecursionError
        too_deep_pkt = _build_multi_radio(sub_id=99, inner_packet=ok_pkt)
        base.dispatch_received_diag_packet(too_deep_pkt)
        self.assertEqual(len(received), 1)

    def test_multi_radio_extracts_sub_id_and_preserves_legacy_modules(self):
        base = BaseInput()
        legacy_calls = []
        sub_aware_calls = []

        class LegacyModule:
            def on_log(self, log_type, log_payload, log_header, timestamp=0):
                legacy_calls.append((log_type, log_payload))

        class SubAwareModule:
            def on_log(self, log_type, log_payload, log_header, timestamp=0, sub_id=0):
                sub_aware_calls.append((log_type, log_payload, sub_id))

        base.modules.extend([LegacyModule(), SubAwareModule()])

        inner_log = _build_diag_log_f(0x1234, b"\xaa\xbb")
        wrapped = _build_multi_radio(sub_id=2, inner_packet=inner_log)
        base.dispatch_received_diag_packet(wrapped)

        self.assertEqual(legacy_calls, [(0x1234, b"\xaa\xbb")])
        self.assertEqual(sub_aware_calls, [(0x1234, b"\xaa\xbb", 2)])

    def test_truncated_signalling_logs_rejected_by_validator(self):
        cases = [
            (WCDMA_SIGNALLING_MESSAGE, b"\x00\x01"),  # < 4 bytes
            (
                WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", 0x84, 0, 4) + b"\x00\x01",
            ),  # < 4B ARFCN/PSC
            (
                WCDMA_SIGNALLING_MESSAGE,
                struct.pack("<BBH", 0x04, 0, 10) + b"\x01\x02",
            ),  # payload < length
            (LOG_GSM_RR_SIGNALING_MESSAGE_C, b"\x00\x01"),  # < 3 bytes
            (LOG_GSM_RR_SIGNALING_MESSAGE_C, struct.pack("<BBB", DCCH, 0, 8) + b"\x01"),
            (LOG_GPRS_MAC_SIGNALLING_MESSAGE_C, b"\x03"),
            (LOG_LTE_RRC_OTA_MSG_LOG_C, b"\x0e\x0c\x00"),  # < 6 bytes
            (
                LOG_LTE_RRC_OTA_MSG_LOG_C,
                b"\x19\x0f\x00\x00\x01\x00\x01",
            ),  # v25 < 8 bytes
            (
                LOG_LTE_RRC_OTA_MSG_LOG_C,
                struct.pack("<BBBBH", 14, 12, 0, 1, 100) + b"\x00\x01",
            ),
            (LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C, b"\x01\x02"),  # < 4 bytes
            (LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C, b"\x01\x00\x00"),  # < 5 bytes
            (
                LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,
                struct.pack("<BI", 1, 10) + b"\xaa\xbb",
            ),
            (LOG_NR_RRC_OTA_MSG_LOG_C, b""),
        ]
        for log_type, payload in cases:
            res = validate_and_parse_signalling_log(log_type, payload)
            self.assertFalse(
                res.valid, f"Expected invalid for 0x{log_type:04x} len={len(payload)}"
            )

        self.assertFalse(validate_unframed_diag_packet(b"").valid)
        self.assertFalse(validate_diag_log_f(b"\x00\x00").valid)
        self.assertFalse(
            validate_multi_radio_cmd(b"\x01\x00\x00\x00\x00\x00\x00").valid
        )


class TestPcapDumperMultiRat(unittest.TestCase):
    """Verify LTE RRC slicing, version mappings, 0x713A NAS slicing, and per-sub RAT tracking."""

    def test_lte_rrc_ota_slices_trailing_padding_with_and_without_sib_mask(self):
        base = BaseInput()
        pcap_buf = _InMemoryPcapFile()
        dumper = PcapDumper(base, pcap_buf, False, False, False)
        base.modules.append(dumper)

        exact_payload = b"\x11\x22\x33\x44\x55"
        padding = b"\xde\xad\xbe\xef"

        # Without SIB mask + trailing padding
        pkt_no_sib = _build_lte_rrc_ota(
            ext_header_ver=14,
            channel_type=LTE_DL_DCCH_v14,
            rrc_payload=exact_payload,
            trailing_padding=padding,
            with_sib_mask=False,
        )
        # With SIB mask + trailing padding
        pkt_with_sib = _build_lte_rrc_ota(
            ext_header_ver=14,
            channel_type=LTE_DL_DCCH_v14,
            rrc_payload=exact_payload,
            trailing_padding=padding,
            with_sib_mask=True,
            sib_mask=0,
        )
        # v25+ 8-byte base header + trailing padding
        pkt_v25 = _build_lte_rrc_ota(
            ext_header_ver=25,
            channel_type=LTE_DL_DCCH_v14,
            rrc_payload=exact_payload,
            trailing_padding=padding,
            with_sib_mask=True,
            sib_mask=0,
        )

        for raw in (pkt_no_sib, pkt_with_sib, pkt_v25):
            base.dispatch_received_diag_packet(
                _build_diag_log_f(LOG_LTE_RRC_OTA_MSG_LOG_C, raw)
            )

        records = _parse_pcap_gsmtap_packets(pcap_buf.getvalue())
        self.assertEqual(len(records), 3)
        for gsmtap_type, gsmtap_subtype, payload in records:
            self.assertEqual(gsmtap_type, GSMTAP_TYPE_LTE_RRC)
            self.assertEqual(gsmtap_subtype, GSMTAP_LTE_RRC_SUB_DL_DCCH_Message)
            self.assertEqual(payload, exact_payload)

    def test_lte_ext_header_versions_17_18_21_22_23_mapped_without_v0_fallback(self):
        base = BaseInput()
        pcap_buf = _InMemoryPcapFile()
        dumper = PcapDumper(base, pcap_buf, False, False, False)
        base.modules.append(dumper)

        # Versions 17, 18 -> v14 table:
        # LTE_DL_CCCH_v14 = 6 -> GSMTAP_LTE_RRC_SUB_DL_CCCH_Message
        # (under v0, 6 would wrongly map to DL_DCCH!)
        for ver in (17, 18):
            raw = _build_lte_rrc_ota(
                ext_header_ver=ver,
                channel_type=LTE_DL_CCCH_v14,
                rrc_payload=b"\xaa\xbb\xcc",
            )
            base.dispatch_received_diag_packet(
                _build_diag_log_f(LOG_LTE_RRC_OTA_MSG_LOG_C, raw)
            )

        # Versions 21, 22, 23 -> v19 table:
        # LTE_DL_CCCH_v19 = 8 -> GSMTAP_LTE_RRC_SUB_DL_CCCH_Message
        # (under v0, 8 would wrongly map to UL_DCCH!)
        # LTE_DL_DCCH_v19 = 9 -> GSMTAP_LTE_RRC_SUB_DL_DCCH_Message
        for ver in (21, 22, 23):
            raw_ccch = _build_lte_rrc_ota(
                ext_header_ver=ver,
                channel_type=LTE_DL_CCCH_v19,
                rrc_payload=b"\x01\x02",
            )
            raw_dcch = _build_lte_rrc_ota(
                ext_header_ver=ver,
                channel_type=LTE_DL_DCCH_v19,
                rrc_payload=b"\x03\x04",
            )
            base.dispatch_received_diag_packet(
                _build_diag_log_f(LOG_LTE_RRC_OTA_MSG_LOG_C, raw_ccch)
            )
            base.dispatch_received_diag_packet(
                _build_diag_log_f(LOG_LTE_RRC_OTA_MSG_LOG_C, raw_dcch)
            )

        records = _parse_pcap_gsmtap_packets(pcap_buf.getvalue())
        self.assertEqual(len(records), 8)
        expected_subtypes = [
            GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,  # v17
            GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,  # v18
            GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,  # v21 CCCH
            GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,  # v21 DCCH
            GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,  # v22 CCCH
            GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,  # v22 DCCH
            GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,  # v23 CCCH
            GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,  # v23 DCCH
        ]
        self.assertEqual([r[1] for r in records], expected_subtypes)

    def test_nas_0x713a_slicing_and_dual_sim_rat_isolation(self):
        base = BaseInput()
        pcap_buf = _InMemoryPcapFile()
        dumper = PcapDumper(base, pcap_buf, False, False, False)
        base.modules.append(dumper)

        # Sub 0 enters 4G
        lte_pkt = _build_lte_rrc_ota(14, LTE_DL_DCCH_v14, b"\x10\x20")
        base.dispatch_received_diag_packet(
            _build_multi_radio(0, _build_diag_log_f(LOG_LTE_RRC_OTA_MSG_LOG_C, lte_pkt))
        )

        # Sub 1 enters 2G
        gsm_pkt = struct.pack("<BBB", DCCH, 0x05, 3) + b"\x05\x08\x01"
        base.dispatch_received_diag_packet(
            _build_multi_radio(
                1, _build_diag_log_f(LOG_GSM_RR_SIGNALING_MESSAGE_C, gsm_pkt)
            )
        )

        self.assertEqual(dumper.current_rat_by_sub[0], "4g")
        self.assertEqual(dumper.current_rat_by_sub[1], "2g")

        # Send 0x713A NAS with trailing padding on sub 0 (4G -> must be filtered)
        nas_exact = b"\x05\x24\x01\x03"
        nas_raw = (
            struct.pack("<BI", 1, len(nas_exact)) + nas_exact + b"\xff\xfe\xfd\xfc"
        )
        base.dispatch_received_diag_packet(
            _build_multi_radio(
                0, _build_diag_log_f(LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C, nas_raw)
            )
        )

        # Send 0x713A NAS with trailing padding on sub 1 (2G -> must be emitted and sliced!)
        base.dispatch_received_diag_packet(
            _build_multi_radio(
                1, _build_diag_log_f(LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C, nas_raw)
            )
        )

        records = _parse_pcap_gsmtap_packets(pcap_buf.getvalue())
        # Expect: 1 LTE RRC (sub 0) + 1 GSM RR (sub 1) + 1 NAS (sub 1) = 3 packets
        self.assertEqual(len(records), 3)
        nas_type, nas_subtype, nas_payload = records[2]
        self.assertEqual(nas_type, GSMTAP_TYPE_ABIS)
        self.assertEqual(nas_subtype, GSMTAP_CHANNEL_SDCCH)
        self.assertEqual(nas_payload, nas_exact)


class TestDecodedSibsDumper(unittest.TestCase):
    """Verify 0x80 ARFCN/PSC strip, SFN 4095->0 wraparound, and per-instance/sub SIB isolation."""

    def test_no_module_level_mutable_sib_globals(self):
        self.assertFalse(
            hasattr(decoded_sibs_dump, "bearer_to_sib_schedule_to_sib_type")
        )
        self.assertFalse(hasattr(decoded_sibs_dump, "bearer_to_sib_type_to_sib"))

    def test_channel_type_0x80_strips_explicit_arfcn_psc_header(self):
        base = BaseInput()
        decoded = []
        errors = []
        dumper = DecodedSibsDumper(
            base,
            on_decoded_sib=lambda sib_type, sib_dict, sib_bytes, sfn, ts: (
                decoded.append((sib_type, sib_dict, sfn))
            ),
            on_sib_decoding_error=lambda err: errors.append(err),
        )
        base.modules.append(dumper)

        bch_uper = _encode_wcdma_bch_complete_mib(sfn_prime=42)
        explicit_arfcn_psc = struct.pack("<HH", 10700, 123)
        # channel_type = 0x80 | RRCLOG_SIG_DL_BCCH_BCH (0x84)
        wcdma_payload = (
            struct.pack("<BBH", 0x80 | RRCLOG_SIG_DL_BCCH_BCH, 0, len(bch_uper))
            + explicit_arfcn_psc
            + bch_uper
            + b"\xaa\xbb"  # trailing padding
        )
        base.dispatch_received_diag_packet(
            _build_multi_radio(
                1, _build_diag_log_f(WCDMA_SIGNALLING_MESSAGE, wcdma_payload)
            )
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(decoded), 1)
        sib_type, sib_dict, sfn = decoded[0]
        self.assertEqual(sib_type, "masterInformationBlock")
        self.assertEqual(sfn, 42)
        self.assertEqual(sib_dict["mib-ValueTag"], 1)

    def test_sfn_4095_to_0_wraparound_and_zero_last_sfn_jump_detection(self):
        mib_bytes = _encode_wcdma_mib_bytes()
        mib_int = int.from_bytes(mib_bytes, "big")
        total_bits = len(mib_bytes) * 8
        split_bits = 24
        first_int = mib_int >> (total_bits - split_bits)
        second_bits = total_bits - split_bits
        second_int = mib_int & ((1 << second_bits) - 1)

        errors = []
        sib = SIB()

        # Segment 0 at SFN 4095
        res0 = sib.add_segment_and_decode(
            radio_bearer=0,
            sfn_prime=4095,
            sib_type="masterInformationBlock",
            segment_index=0,
            is_final=False,
            segment_data_int=first_int,
            segment_data_bitlen=split_bits,
            on_sib_decoding_error=errors.append,
        )
        self.assertIsNone(res0)
        self.assertEqual(errors, [])

        # Segment 1 at SFN 0 -> delta = (0 - 4095) % 4096 = 1 -> valid!
        res1 = sib.add_segment_and_decode(
            radio_bearer=0,
            sfn_prime=0,
            sib_type="masterInformationBlock",
            segment_index=1,
            is_final=True,
            segment_data_int=second_int,
            segment_data_bitlen=second_bits,
            on_sib_decoding_error=errors.append,
        )
        self.assertEqual(errors, [])
        self.assertIsNotNone(res1)
        self.assertEqual(res1[0], "masterInformationBlock")
        self.assertEqual(res1[1]["mib-ValueTag"], 1)

        # Now verify explicit `self.last_sfn is not None` when last_sfn == 0:
        # Jump from SFN 0 to SFN 20 (delta=20 > 16) must trigger error and reset state.
        sib2 = SIB()
        jump_errors = []
        sib2.add_segment_and_decode(
            0,
            0,
            "masterInformationBlock",
            0,
            False,
            first_int,
            split_bits,
            jump_errors.append,
        )
        res_jump = sib2.add_segment_and_decode(
            0,
            20,
            "masterInformationBlock",
            1,
            True,
            second_int,
            second_bits,
            jump_errors.append,
        )
        self.assertIsNone(res_jump)
        self.assertEqual(len(jump_errors), 1)

    def test_per_instance_and_per_subscription_sib_isolation_and_pcap_subclass(self):
        # Build two distinct segmented MIBs (MCC 208 vs MCC 310)
        mib_a = _encode_wcdma_mib_bytes(mcc=(2, 0, 8), mnc=(0, 1))
        mib_b = _encode_wcdma_mib_bytes(mcc=(3, 1, 0), mnc=(4, 1))

        def _split_segments(mib_bytes, sfn0, sfn1):
            # firstSegment uses fixed 222-bit data; pad remaining bits with 0 in lastSegmentShort
            # Wait: let's split 222 bits for firstSegment? Since mib_bytes is 7 bytes (56 bits),
            # firstSegment fixed is 222 bits which holds the whole MIB + 0-padding, and lastSegmentShort
            # adds 8 bits of trailing 0-padding (UPER ignores trailing padding).
            mib_int = int.from_bytes(mib_bytes, "big")
            total_bits = len(mib_bytes) * 8
            seg0_int = mib_int << (222 - total_bits)
            seg0_uper = _encode_wcdma_bch_segment(
                sfn0, "firstSegment", "masterInformationBlock", seg0_int, 222
            )
            seg1_uper = _encode_wcdma_bch_segment(
                sfn1, "lastSegmentShort", "masterInformationBlock", 0, 8, seg_index=1
            )
            return seg0_uper, seg1_uper

        a0, a1 = _split_segments(mib_a, 100, 101)
        b0, b1 = _split_segments(mib_b, 200, 201)

        def _wrap_wcdma(sub_id, uper_bytes):
            payload = (
                struct.pack("<BBH", 0x80 | RRCLOG_SIG_DL_BCCH_BCH, 0, len(uper_bytes))
                + struct.pack("<HH", 10700, 50)
                + uper_bytes
            )
            return _build_multi_radio(
                sub_id, _build_diag_log_f(WCDMA_SIGNALLING_MESSAGE, payload)
            )

        base = BaseInput()
        decoded_1 = []
        decoded_2 = []
        errors_1 = []
        dumper_1 = DecodedSibsDumper(
            base,
            on_decoded_sib=lambda t, d, b, sfn, ts: decoded_1.append((t, d, sfn)),
            on_sib_decoding_error=errors_1.append,
        )
        dumper_2 = DecodedSibsDumper(
            base,
            on_decoded_sib=lambda t, d, b, sfn, ts: decoded_2.append((t, d, sfn)),
            on_sib_decoding_error=lambda e: None,
        )
        base.modules.append(dumper_1)

        # Interleave sub 0 and sub 1 segments on dumper_1
        base.dispatch_received_diag_packet(_wrap_wcdma(0, a0))
        base.dispatch_received_diag_packet(_wrap_wcdma(1, b0))
        # Verify dumper_2 has completely isolated empty state
        self.assertEqual(len(dumper_2._sub_to_bearer_to_sib), 0)

        base.dispatch_received_diag_packet(_wrap_wcdma(0, a1))
        base.dispatch_received_diag_packet(_wrap_wcdma(1, b1))

        self.assertEqual(errors_1, [])
        self.assertEqual(len(decoded_1), 2)
        self.assertEqual(
            decoded_1[0][1]["plmn-Type"][1]["plmn-Identity"]["mcc"], [2, 0, 8]
        )
        self.assertEqual(
            decoded_1[1][1]["plmn-Type"][1]["plmn-Identity"]["mcc"], [3, 1, 0]
        )

        # Verify PcapDumper subclass with reassemble_sibs=True works safely without AttributeError
        pcap_base = BaseInput()
        pcap_buf = _InMemoryPcapFile()
        pcap_dumper = PcapDumper(pcap_base, pcap_buf, True, False, False)
        pcap_base.modules.append(pcap_dumper)

        pcap_base.dispatch_received_diag_packet(_wrap_wcdma(0, a0))
        pcap_base.dispatch_received_diag_packet(_wrap_wcdma(0, a1))

        records = _parse_pcap_gsmtap_packets(pcap_buf.getvalue())
        # Expect: 2 BCCH_BCH RRC frames + 1 reassembled MasterInformationBlock = 3
        self.assertEqual(len(records), 3)
        self.assertEqual(
            [r[:2] for r in records],
            [
                (GSMTAP_TYPE_UMTS_RRC, GSMTAP_RRC_SUB_BCCH_BCH_Message),
                (GSMTAP_TYPE_UMTS_RRC, GSMTAP_RRC_SUB_BCCH_BCH_Message),
                (GSMTAP_TYPE_UMTS_RRC, GSMTAP_RRC_SUB_MasterInformationBlock),
            ],
        )


if __name__ == "__main__":
    unittest.main()
