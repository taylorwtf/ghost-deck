#!/usr/bin/env python3
"""Modular Qualcomm DIAG multi-RAT & LTE NAS signalling parsers.

Framing follows QCSuper (`qcsuper/protocol/log_types.py`,
`qcsuper/modules/pcap_dump.py`, and
`qcsuper/modules/wireshark_plugin/diag_nr_rrc_dissector.lua`).

Zero-mock fidelity: only fields directly present in the binary payload are
extracted; encrypted/unknown fields are never fabricated.
"""

import struct

# 2G GSM RR
LOG_GSM_RR_SIGNALING = 0x512F

# 3G WCDMA RRC
LOG_WCDMA_SIGNALLING = 0x412F

# 4G LTE NAS (unencrypted OTA)
LOG_LTE_NAS_ESM_OTA_IN = 0xB0E2
LOG_LTE_NAS_ESM_OTA_OUT = 0xB0E3
LOG_LTE_NAS_EMM_OTA_IN = 0xB0EC
LOG_LTE_NAS_EMM_OTA_OUT = 0xB0ED

# 5G NR RRC
LOG_NR_RRC_OTA = 0xB821

# GSM RR channel types (log_types.py:14-22)
GSM_CH_NAMES = {
    0x00: "DCCH",
    0x01: "BCCH",
    0x02: "L2_RACH",
    0x03: "CCCH",
    0x04: "SACCH",
    0x05: "SDCCH",
    0x06: "FACCH_F",
    0x07: "FACCH_H",
    0x08: "L2_RACH_WITH_NO_DELAY",
}

# WCDMA RRC channel types (log_types.py:100-110)
WCDMA_UL_CHANNELS = {0, 1}
WCDMA_IGNORED_CHANNELS = {9, 10, 0x89, 0xF0, 254, 255}
WCDMA_CH_NAMES = {
    0: "UL_CCCH",
    1: "UL_DCCH",
    2: "DL_CCCH",
    3: "DL_DCCH",
    4: "DL_BCCH_BCH",
    5: "DL_BCCH_FACH",
    6: "DL_PCCH",
    7: "DL_MCCH",
    8: "DL_MSCH",
}

# 3GPP TS 24.301 EMM message types (selected high-value signalling messages)
LTE_EMM_MSG_NAMES = {
    0x41: "ATTACH_REQUEST",
    0x42: "ATTACH_ACCEPT",
    0x43: "ATTACH_COMPLETE",
    0x44: "ATTACH_REJECT",
    0x45: "DETACH_REQUEST",
    0x46: "DETACH_ACCEPT",
    0x48: "TAU_REQUEST",
    0x49: "TAU_ACCEPT",
    0x4A: "TAU_COMPLETE",
    0x4B: "TAU_REJECT",
    0x4C: "EXTENDED_SERVICE_REQUEST",
    0x4E: "SERVICE_REJECT",
    0x50: "GUTI_REALLOCATION_COMMAND",
    0x51: "GUTI_REALLOCATION_COMPLETE",
    0x52: "AUTHENTICATION_REQUEST",
    0x53: "AUTHENTICATION_RESPONSE",
    0x54: "AUTHENTICATION_REJECT",
    0x55: "IDENTITY_REQUEST",
    0x56: "IDENTITY_RESPONSE",
    0x5C: "AUTHENTICATION_FAILURE",
    0x5D: "SECURITY_MODE_COMMAND",
    0x5E: "SECURITY_MODE_COMPLETE",
    0x5F: "SECURITY_MODE_REJECT",
    0x60: "EMM_STATUS",
    0x61: "EMM_INFORMATION",
}

# 3GPP TS 24.301 ESM message types (selected high-value signalling messages)
LTE_ESM_MSG_NAMES = {
    0xC1: "ACTIVATE_DEFAULT_EPS_BEARER_REQ",
    0xC2: "ACTIVATE_DEFAULT_EPS_BEARER_ACCEPT",
    0xC3: "ACTIVATE_DEFAULT_EPS_BEARER_REJECT",
    0xC5: "ACTIVATE_DEDICATED_EPS_BEARER_REQ",
    0xCD: "DEACTIVATE_EPS_BEARER_REQ",
    0xD0: "PDN_CONNECTIVITY_REQUEST",
    0xD1: "PDN_CONNECTIVITY_REJECT",
    0xD2: "PDN_DISCONNECT_REQUEST",
    0xD9: "ESM_INFORMATION_REQUEST",
    0xDA: "ESM_INFORMATION_RESPONSE",
    0xE8: "ESM_STATUS",
}

# NR RRC OTA PDU types (diag_nr_rrc_dissector.lua:56-106)
NR_RRC_PDU_NAMES = {
    0x01: "BCCH_BCH",
    0x02: "BCCH_DL_SCH",
    0x03: "DL_CCCH",
    0x04: "DL_DCCH",
    0x05: "PCCH",
    0x06: "UL_CCCH",
    0x07: "UL_CCCH1",
    0x08: "UL_DCCH",
    0x09: "RRC_RECONFIGURATION",
    0x0A: "UL_DCCH",
    0x0F: "INTERNAL_CONTAINER_A",
    0x10: "INTERNAL_CONTAINER_B",
    0x11: "INTERNAL_CONTAINER_C",
    0x12: "INTERNAL_CONTAINER_D",
    0x18: "RADIO_BEARER_CONFIG",
    0x19: "RADIO_BEARER_CONFIG",
    0x1A: "RADIO_BEARER_CONFIG",
    0x1E: "UE_CAPABILITY_NR",
    0x1F: "UE_CAPABILITY_MRDC",
}

NR_RRC_PDU_NAMES_V26 = {
    0x07: "UL_CCCH",
    0x09: "UL_DCCH",
}


def parse_lte_nas(log_type, body, ts):
    """Parse LTE NAS ESM/EMM OTA log packets (0xB0E2, 0xB0E3, 0xB0EC, 0xB0ED).

    Header (4 bytes): <BBBB (ext_header_ver, rrc_rel, rrc_ver_minor, rrc_ver_major).
    Followed by raw NAS signalling PDU.
    """
    if len(body) < 4:
        return None
    ext_ver, rrc_rel, rrc_minor, rrc_major = struct.unpack_from("<BBBB", body, 0)
    nas_pdu = body[4:]

    is_uplink = log_type in (LOG_LTE_NAS_ESM_OTA_OUT, LOG_LTE_NAS_EMM_OTA_OUT)
    is_esm = log_type in (LOG_LTE_NAS_ESM_OTA_IN, LOG_LTE_NAS_ESM_OTA_OUT)
    channel = "ESM" if is_esm else "EMM"
    direction = "UL" if is_uplink else "DL"

    msg_type = None
    if len(nas_pdu) >= 2:
        pd = nas_pdu[0] & 0x0F
        sec_hdr = (nas_pdu[0] >> 4) & 0x0F
        if pd == 0x07:  # EMM
            if sec_hdr == 0:
                code = nas_pdu[1]
                msg_type = LTE_EMM_MSG_NAMES.get(code, "0x%02x" % code)
            else:
                msg_type = "SEC_HDR_%d" % sec_hdr
        elif pd == 0x02 and len(nas_pdu) >= 3:  # ESM
            code = nas_pdu[2]
            msg_type = LTE_ESM_MSG_NAMES.get(code, "0x%02x" % code)
        else:
            msg_type = "0x%02x" % nas_pdu[1]

    return {
        "ts": ts,
        "log_type": log_type,
        "rat": "LTE_NAS",
        "direction": direction,
        "channel": channel,
        "msg_type": msg_type or channel,
        "payload_len": len(nas_pdu),
        "meta": {
            "ext_ver": ext_ver,
            "rrc_rel": rrc_rel,
            "rrc_ver": "%d.%d" % (rrc_major, rrc_minor),
        },
    }


def parse_gsm_rr(log_type, body, ts):
    """Parse 2G GSM RR signalling packet (0x512F).

    Header (3 bytes): <BBB (channel_type, message_type, length).
    Bit 7 of channel_type == 0 means uplink, 1 means downlink.
    """
    if len(body) < 3:
        return None
    channel_type, message_type, length = struct.unpack_from("<BBB", body, 0)
    is_uplink = not bool(channel_type & 0x80)
    ch_id = channel_type & 0x7F
    channel = GSM_CH_NAMES.get(ch_id)
    if channel is None:
        return None
    payload = body[3 : 3 + length]
    return {
        "ts": ts,
        "log_type": log_type,
        "rat": "GSM",
        "direction": "UL" if is_uplink else "DL",
        "channel": channel,
        "msg_type": "0x%02x" % message_type,
        "payload_len": len(payload),
        "meta": {"declared_len": length},
    }


def parse_wcdma_rrc(log_type, body, ts):
    """Parse 3G WCDMA RRC signalling packet (0x412F).

    Header (4 bytes): <BBH (channel_type, radio_bearer, length).
    If channel_type >= 0x80 (and not an ignored container), subtract 0x80 and
    skip 4 extra bytes (explicit ARFCN/PSC).
    """
    if len(body) < 4:
        return None
    channel_type, radio_bearer, length = struct.unpack_from("<BBH", body, 0)
    if channel_type in WCDMA_IGNORED_CHANNELS:
        return None
    offset = 4
    if channel_type >= 0x80:
        channel_type -= 0x80
        offset += 4
        if len(body) < offset:
            return None
    channel = WCDMA_CH_NAMES.get(channel_type)
    if channel is None:
        return None
    is_uplink = channel_type in WCDMA_UL_CHANNELS
    payload = body[offset : offset + length]
    return {
        "ts": ts,
        "log_type": log_type,
        "rat": "WCDMA",
        "direction": "UL" if is_uplink else "DL",
        "channel": channel,
        "msg_type": channel,
        "payload_len": len(payload),
        "meta": {"radio_bearer": radio_bearer, "declared_len": length},
    }


def _nr_direction(channel):
    if channel.startswith("UL_") or channel.startswith("UE_CAPABILITY"):
        return "UL"
    if channel.startswith("INTERNAL_"):
        return "INTERNAL"
    if channel.startswith(("DL_", "BCCH_", "PCCH", "RRC_", "RADIO_BEARER")):
        return "DL"
    return "UNKNOWN"


def parse_nr_rrc(log_type, body, ts):
    """Parse 5G NR RRC OTA log packet (0xB821).

    Supports v17+ (31-byte header, with v26 PDU renumbering), legacy (<17,
    24-byte header), and minimal fallback when shorter payloads are present.
    """
    if len(body) < 1:
        return None
    pkt_ver = body[0]
    meta = {"pkt_ver": pkt_ver}

    if pkt_ver >= 17 and len(body) >= 31:
        rrc_rel = body[4]
        rb_id = body[6]
        pci = struct.unpack_from("<H", body, 7)[0]
        nrarfcn = struct.unpack_from("<I", body, 17)[0]
        pdu_type = body[24]
        msg_len = struct.unpack_from("<H", body, 29)[0]
        if pkt_ver >= 26 and pdu_type in NR_RRC_PDU_NAMES_V26:
            channel = NR_RRC_PDU_NAMES_V26[pdu_type]
        else:
            channel = NR_RRC_PDU_NAMES.get(pdu_type, "PDU_0x%02x" % pdu_type)
        avail = max(0, len(body) - 31)
        payload_len = msg_len if msg_len <= avail else avail
        meta.update({"pci": pci, "nrarfcn": nrarfcn, "rrc_rel": rrc_rel, "rb_id": rb_id})
        return {
            "ts": ts,
            "log_type": log_type,
            "rat": "NR",
            "direction": _nr_direction(channel),
            "channel": channel,
            "msg_type": channel,
            "payload_len": payload_len,
            "meta": meta,
        }

    if pkt_ver < 17 and len(body) >= 24:
        tentative_len = struct.unpack_from("<H", body, 22)[0]
        if pkt_ver >= 14 or (pkt_ver > 7 and len(body) != 24 + tentative_len):
            extra_off = 0
        else:
            extra_off = 1
        pci = struct.unpack_from("<H", body, 7)[0]
        pdu_type = body[16 + extra_off]
        msg_len = struct.unpack_from("<H", body, 21 + extra_off)[0]
        channel = NR_RRC_PDU_NAMES.get(pdu_type, "PDU_0x%02x" % pdu_type)
        hdr_len = 23 + extra_off
        avail = max(0, len(body) - hdr_len)
        payload_len = msg_len if msg_len <= avail else avail
        meta.update({"pci": pci})
        return {
            "ts": ts,
            "log_type": log_type,
            "rat": "NR",
            "direction": _nr_direction(channel),
            "channel": channel,
            "msg_type": channel,
            "payload_len": payload_len,
            "meta": meta,
        }

    # Short/unrecognized NR RRC payload: record honest minimal metadata
    return {
        "ts": ts,
        "log_type": log_type,
        "rat": "NR",
        "direction": "UNKNOWN",
        "channel": "NR_RRC_OTA",
        "msg_type": "v%d" % pkt_ver,
        "payload_len": len(body),
        "meta": meta,
    }


DIAG_PARSERS = {
    LOG_LTE_NAS_ESM_OTA_IN: parse_lte_nas,
    LOG_LTE_NAS_ESM_OTA_OUT: parse_lte_nas,
    LOG_LTE_NAS_EMM_OTA_IN: parse_lte_nas,
    LOG_LTE_NAS_EMM_OTA_OUT: parse_lte_nas,
    LOG_GSM_RR_SIGNALING: parse_gsm_rr,
    LOG_WCDMA_SIGNALLING: parse_wcdma_rrc,
    LOG_NR_RRC_OTA: parse_nr_rrc,
}


def dispatch_diag_log(log_type, body, ts):
    """Dispatch a DIAG log record to its registered parser, or return None."""
    parser = DIAG_PARSERS.get(log_type)
    if parser is None:
        return None
    try:
        return parser(log_type, body, ts)
    except Exception:
        return None
