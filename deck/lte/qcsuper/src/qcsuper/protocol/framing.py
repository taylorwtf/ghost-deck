#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from collections import namedtuple
from logging import debug
from struct import calcsize, pack, unpack, unpack_from
from threading import Lock
from time import monotonic

from .gsmtap import (
    GSMTAP_CHANNEL_ACCH,
    GSMTAP_CHANNEL_BCCH,
    GSMTAP_CHANNEL_CCCH,
    GSMTAP_CHANNEL_PACCH,
    GSMTAP_CHANNEL_RACH,
    GSMTAP_CHANNEL_SDCCH,
    GSMTAP_CHANNEL_TCH_F,
    GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message,
    GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message,
    GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    GSMTAP_LTE_RRC_SUB_DL_CCCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    GSMTAP_LTE_RRC_SUB_DL_DCCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_MCCH_Message,
    GSMTAP_LTE_RRC_SUB_PCCH_Message,
    GSMTAP_LTE_RRC_SUB_PCCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
    GSMTAP_LTE_RRC_SUB_UL_CCCH_Message_NB,
    GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
    GSMTAP_LTE_RRC_SUB_UL_DCCH_Message_NB,
    GSMTAP_TYPE_ABIS,
)
from .log_types import (
    BCCH,
    CCCH,
    DCCH,
    DL_PACCH_CHANNEL,
    FACCH_F,
    FACCH_H,
    L2_RACH,
    L2_RACH_WITH_NO_DELAY,
    LOG_DATA_PROTOCOL_LOGGING_C,
    LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_RX_FULL_C,
    LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_TX_FULL_C,
    LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
    LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,
    LTE_BCCH_BCH_NB,
    LTE_BCCH_BCH_v0,
    LTE_BCCH_BCH_v9,
    LTE_BCCH_BCH_v14,
    LTE_BCCH_BCH_v19,
    LTE_BCCH_DL_SCH_NB,
    LTE_BCCH_DL_SCH_v0,
    LTE_BCCH_DL_SCH_v9,
    LTE_BCCH_DL_SCH_v14,
    LTE_BCCH_DL_SCH_v19,
    LTE_DL_CCCH_NB,
    LTE_DL_CCCH_v0,
    LTE_DL_CCCH_v9,
    LTE_DL_CCCH_v14,
    LTE_DL_CCCH_v19,
    LTE_DL_DCCH_NB,
    LTE_DL_DCCH_v0,
    LTE_DL_DCCH_v9,
    LTE_DL_DCCH_v14,
    LTE_DL_DCCH_v19,
    LTE_MCCH_v0,
    LTE_MCCH_v9,
    LTE_MCCH_v14,
    LTE_MCCH_v19,
    LTE_PCCH_NB,
    LTE_PCCH_v0,
    LTE_PCCH_v9,
    LTE_PCCH_v14,
    LTE_PCCH_v19,
    LTE_UL_CCCH_NB,
    LTE_UL_CCCH_v0,
    LTE_UL_CCCH_v9,
    LTE_UL_CCCH_v14,
    LTE_UL_CCCH_v19,
    LTE_UL_DCCH_NB,
    LTE_UL_DCCH_v0,
    LTE_UL_DCCH_v9,
    LTE_UL_DCCH_v14,
    LTE_UL_DCCH_v19,
    PACCH_RRBP_CHANNEL,
    PACKET_CHANNEL_REQUEST,
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
    RRCLOG_SIG_UL_CCCH,
    RRCLOG_SIG_UL_DCCH,
    SACCH,
    SDCCH,
    UL_PACCH_CHANNEL,
)

PCAP_SNAPLEN = 65535
PCAP_MAGIC = 0xA1B2C3D4
PCAP_VERSION_MAJOR = 2
PCAP_VERSION_MINOR = 4
PCAP_LINKTYPE_RAW = 101

DPL_LOG_TYPES = frozenset(
    {
        LOG_DATA_PROTOCOL_LOGGING_C,
        LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_TX_FULL_C,
        LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_RX_FULL_C,
    }
)

_WCDMA_IGNORED_RAW_CHANNELS = frozenset(
    {
        254,
        255,
        0x89,
        0xF0,
        RRCLOG_EXTENSION_SIB,
        RRCLOG_SIB_CONTAINER,
    }
)

_WCDMA_IGNORED_CHANNELS = frozenset(
    {
        RRCLOG_EXTENSION_SIB,
        RRCLOG_SIB_CONTAINER,
    }
)

_GSM_RR_CHANNEL_MAP = {
    DCCH: GSMTAP_CHANNEL_SDCCH,
    BCCH: GSMTAP_CHANNEL_BCCH,
    L2_RACH: GSMTAP_CHANNEL_RACH,
    CCCH: GSMTAP_CHANNEL_CCCH,
    SACCH: GSMTAP_CHANNEL_SDCCH | GSMTAP_CHANNEL_ACCH,
    SDCCH: GSMTAP_CHANNEL_SDCCH,
    FACCH_F: GSMTAP_CHANNEL_TCH_F | GSMTAP_CHANNEL_ACCH,
    FACCH_H: GSMTAP_CHANNEL_TCH_F | GSMTAP_CHANNEL_ACCH,
    L2_RACH_WITH_NO_DELAY: GSMTAP_CHANNEL_RACH,
}

_GPRS_MAC_CHANNEL_MAP = {
    PACCH_RRBP_CHANNEL: GSMTAP_CHANNEL_PACCH,
    UL_PACCH_CHANNEL: GSMTAP_CHANNEL_PACCH,
    DL_PACCH_CHANNEL: GSMTAP_CHANNEL_PACCH,
}

_LTE_RRC_NB_CHANNELS = {
    LTE_BCCH_BCH_NB: GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message_NB,
    LTE_BCCH_DL_SCH_NB: GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message_NB,
    LTE_PCCH_NB: GSMTAP_LTE_RRC_SUB_PCCH_Message_NB,
    LTE_DL_CCCH_NB: GSMTAP_LTE_RRC_SUB_DL_CCCH_Message_NB,
    LTE_DL_DCCH_NB: GSMTAP_LTE_RRC_SUB_DL_DCCH_Message_NB,
    LTE_UL_CCCH_NB: GSMTAP_LTE_RRC_SUB_UL_CCCH_Message_NB,
    LTE_UL_DCCH_NB: GSMTAP_LTE_RRC_SUB_UL_DCCH_Message_NB,
}

_LTE_RRC_V14_CHANNELS = {
    LTE_BCCH_BCH_v14: GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message,
    LTE_BCCH_DL_SCH_v14: GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message,
    LTE_MCCH_v14: GSMTAP_LTE_RRC_SUB_MCCH_Message,
    LTE_PCCH_v14: GSMTAP_LTE_RRC_SUB_PCCH_Message,
    LTE_DL_CCCH_v14: GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    LTE_DL_DCCH_v14: GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    LTE_UL_CCCH_v14: GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
    LTE_UL_DCCH_v14: GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
}

_LTE_RRC_V19_CHANNELS = {
    LTE_BCCH_BCH_v19: GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message,
    LTE_BCCH_DL_SCH_v19: GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message,
    LTE_MCCH_v19: GSMTAP_LTE_RRC_SUB_MCCH_Message,
    LTE_PCCH_v19: GSMTAP_LTE_RRC_SUB_PCCH_Message,
    LTE_DL_CCCH_v19: GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    LTE_DL_DCCH_v19: GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    LTE_UL_CCCH_v19: GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
    LTE_UL_DCCH_v19: GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
}

_LTE_RRC_V9_CHANNELS = {
    LTE_BCCH_BCH_v9: GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message,
    LTE_BCCH_DL_SCH_v9: GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message,
    LTE_MCCH_v9: GSMTAP_LTE_RRC_SUB_MCCH_Message,
    LTE_PCCH_v9: GSMTAP_LTE_RRC_SUB_PCCH_Message,
    LTE_DL_CCCH_v9: GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    LTE_DL_DCCH_v9: GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    LTE_UL_CCCH_v9: GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
    LTE_UL_DCCH_v9: GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
}

_LTE_RRC_V0_CHANNELS = {
    LTE_BCCH_BCH_v0: GSMTAP_LTE_RRC_SUB_BCCH_BCH_Message,
    LTE_BCCH_DL_SCH_v0: GSMTAP_LTE_RRC_SUB_BCCH_DL_SCH_Message,
    LTE_MCCH_v0: GSMTAP_LTE_RRC_SUB_MCCH_Message,
    LTE_PCCH_v0: GSMTAP_LTE_RRC_SUB_PCCH_Message,
    LTE_DL_CCCH_v0: GSMTAP_LTE_RRC_SUB_DL_CCCH_Message,
    LTE_DL_DCCH_v0: GSMTAP_LTE_RRC_SUB_DL_DCCH_Message,
    LTE_UL_CCCH_v0: GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
    LTE_UL_DCCH_v0: GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
}

_LTE_RRC_UPLINK_SUBTYPES = frozenset(
    {
        GSMTAP_LTE_RRC_SUB_UL_CCCH_Message,
        GSMTAP_LTE_RRC_SUB_UL_DCCH_Message,
        GSMTAP_LTE_RRC_SUB_UL_CCCH_Message_NB,
        GSMTAP_LTE_RRC_SUB_UL_DCCH_Message_NB,
    }
)


class FramingError(ValueError):
    """Raised when a radio log payload fails header or length validation."""


WcdmaFrame = namedtuple(
    'WcdmaFrame', ['channel_type', 'radio_bearer', 'payload', 'is_uplink']
)
GsmRrFrame = namedtuple(
    'GsmRrFrame',
    [
        'channel_type',
        'message_type',
        'gsmtap_channel_type',
        'interface_type',
        'payload',
        'is_uplink',
    ],
)
GprsMacFrame = namedtuple(
    'GprsMacFrame',
    ['channel_type', 'message_type', 'gsmtap_channel_type', 'payload', 'is_uplink'],
)
LteRrcFrame = namedtuple(
    'LteRrcFrame',
    ['ext_header_ver', 'channel_type', 'gsmtap_channel_type', 'payload', 'is_uplink'],
)
LteNasFrame = namedtuple('LteNasFrame', ['payload', 'is_uplink'])
UmtsNasFrame = namedtuple('UmtsNasFrame', ['payload', 'is_uplink'])


def parse_wcdma_signalling(log_payload):
    """Parse and validate a WCDMA_SIGNALLING_MESSAGE (0x412f) log payload.

    Returns a WcdmaFrame, or None for intentionally ignored channels (MIB,
    extension SIB, or SIB container). Raises FramingError on truncation.
    """
    if len(log_payload) < 4:
        raise FramingError(
            'Truncated WCDMA_SIGNALLING_MESSAGE header (%d bytes)'
            % len(log_payload)
        )

    (channel_type, radio_bearer, length), signalling_message = (
        unpack('<BBH', log_payload[:4]),
        log_payload[4:],
    )

    if channel_type in _WCDMA_IGNORED_RAW_CHANNELS:
        return None

    if channel_type >= 0x80:  # Explicit ARFCN/PSC prefix
        if len(signalling_message) < 4:
            raise FramingError(
                'Truncated WCDMA_SIGNALLING_MESSAGE ARFCN/PSC header (%d bytes)'
                % len(log_payload)
            )
        channel_type -= 0x80
        signalling_message = signalling_message[4:]

    if channel_type in _WCDMA_IGNORED_CHANNELS:
        return None

    if len(signalling_message) < length:
        raise FramingError(
            'Truncated WCDMA_SIGNALLING_MESSAGE payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    is_uplink = channel_type in (RRCLOG_SIG_UL_CCCH, RRCLOG_SIG_UL_DCCH)
    return WcdmaFrame(
        channel_type=channel_type,
        radio_bearer=radio_bearer,
        payload=signalling_message[:length],
        is_uplink=is_uplink,
    )


def parse_gsm_rr_signalling(log_payload):
    """Parse and validate a LOG_GSM_RR_SIGNALING_MESSAGE_C (0x512f) payload.

    Strips the 1-byte L2 pseudo-length on BCCH/CCCH channels after verifying
    at least 2 payload bytes are present. Raises FramingError on truncation or
    unknown channel type.
    """
    if len(log_payload) < 3:
        raise FramingError(
            'Truncated LOG_GSM_RR_SIGNALING_MESSAGE_C header (%d bytes)'
            % len(log_payload)
        )

    (channel_type, message_type, length), signalling_message = (
        unpack('<BBB', log_payload[:3]),
        log_payload[3:],
    )

    if len(signalling_message) < length:
        raise FramingError(
            'Truncated LOG_GSM_RR_SIGNALING_MESSAGE_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    packet = signalling_message[:length]
    is_uplink = not bool(channel_type & 0x80)
    gsmtap_channel_type = _GSM_RR_CHANNEL_MAP.get(channel_type & 0x7F)

    if gsmtap_channel_type is None:
        raise FramingError(
            'Unknown log type received for LOG_GSM_RR_SIGNALING_MESSAGE_C: %d'
            % channel_type
        )

    if gsmtap_channel_type in (GSMTAP_CHANNEL_BCCH, GSMTAP_CHANNEL_CCCH):
        if len(packet) < 2:
            raise FramingError(
                'Truncated GSM BCCH/CCCH payload (%d bytes)' % len(packet)
            )
        packet = packet[1:]

    return GsmRrFrame(
        channel_type=channel_type,
        message_type=message_type,
        gsmtap_channel_type=gsmtap_channel_type,
        interface_type=GSMTAP_TYPE_ABIS,
        payload=packet,
        is_uplink=is_uplink,
    )


def parse_gprs_mac_signalling(log_payload):
    """Parse and validate a LOG_GPRS_MAC_SIGNALLING_MESSAGE_C (0x5226) payload.

    Returns a GprsMacFrame, or None for ignored internal frames
    (PACKET_CHANNEL_REQUEST or channel_type == 255). Raises FramingError on
    truncation or unknown channel type.
    """
    if len(log_payload) < 3:
        raise FramingError(
            'Truncated LOG_GPRS_MAC_SIGNALLING_MESSAGE_C header (%d bytes)'
            % len(log_payload)
        )

    (channel_type, message_type, length), signalling_message = (
        unpack('<BBB', log_payload[:3]),
        log_payload[3:],
    )

    if message_type == PACKET_CHANNEL_REQUEST:
        return None

    if len(signalling_message) < length:
        raise FramingError(
            'Truncated LOG_GPRS_MAC_SIGNALLING_MESSAGE_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    if channel_type == 255:
        return None

    gsmtap_channel_type = _GPRS_MAC_CHANNEL_MAP.get(channel_type)
    if gsmtap_channel_type is None:
        raise FramingError(
            'Unknown log type received for LOG_GPRS_MAC_SIGNALLING_MESSAGE_C: %d'
            % channel_type
        )

    payload_type_ctrl_no_opt_octet = 1  # Protocol constant from Wireshark
    packet = bytes(
        [
            payload_type_ctrl_no_opt_octet << 6,
            *signalling_message[:length],
        ]
    )
    is_uplink = not bool(channel_type & 0x80)

    return GprsMacFrame(
        channel_type=channel_type,
        message_type=message_type,
        gsmtap_channel_type=gsmtap_channel_type,
        payload=packet,
        is_uplink=is_uplink,
    )


def parse_lte_rrc_ota(log_payload):
    """Parse and validate a LOG_LTE_RRC_OTA_MSG_LOG_C (0xb0c0) payload.

    Returns an LteRrcFrame, or None for ignored channels (254, 255).
    Raises FramingError on truncation or unknown channel type.
    """
    if len(log_payload) < 6:
        raise FramingError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C header (%d bytes)'
            % len(log_payload)
        )

    (ext_header_ver, _rrc_rel, _rrc_ver, _bearer_id, _phy_cellid), ext_header = (
        unpack('<BBBBH', log_payload[:6]),
        log_payload[6:],
    )

    if ext_header_ver >= 25:  # Handle post-NR releases
        if len(log_payload) < 8:
            raise FramingError(
                'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C v%d header (%d bytes)'
                % (ext_header_ver, len(log_payload))
            )
        (
            ext_header_ver,
            _rrc_rel,
            _rrc_ver,
            _nc_rrc_rel,
            _bearer_id,
            _phy_cellid,
        ), ext_header = (unpack('<BBBHBH', log_payload[:8]), log_payload[8:])

    freq_type = 'H' if ext_header_ver < 8 else 'I'

    base_header_spec = '<' + freq_type + 'HBH'
    base_header_size = calcsize(base_header_spec)
    if len(ext_header) < base_header_size:
        raise FramingError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C extended header (%d bytes)'
            % len(log_payload)
        )

    sib_header_spec = '<' + freq_type + 'HB4xH'
    sib_header_size = calcsize(sib_header_spec)

    base_len = unpack_from('<H', ext_header, base_header_size - 2)[0]
    avail_base = len(ext_header) - base_header_size

    header_spec = base_header_spec
    if base_len != avail_base and len(ext_header) >= sib_header_size:
        sib_len = unpack_from('<H', ext_header, sib_header_size - 2)[0]
        avail_sib = len(ext_header) - sib_header_size
        if sib_len == avail_sib or (
            (base_len == 0 or base_len > avail_base) and sib_len <= avail_sib
        ):
            header_spec = sib_header_spec

    header_size = calcsize(header_spec)
    (_freq, _sfn, channel_type, length), packet = (
        unpack_from(header_spec, ext_header),
        ext_header[header_size:],
    )

    if len(packet) < length:
        raise FramingError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C payload (declared %d bytes, got %d)'
            % (length, len(packet))
        )

    packet = packet[:length]

    if channel_type in (254, 255):
        return None

    if LTE_UL_DCCH_NB < channel_type <= LTE_UL_DCCH_NB + 9:
        channel_type -= 9

    channel_lookup_table = dict(_LTE_RRC_NB_CHANNELS)
    if ext_header_ver in (14, 15, 16, 20, 24, 25):
        channel_lookup_table.update(_LTE_RRC_V14_CHANNELS)
    elif ext_header_ver == 19 or ext_header_ver >= 26:
        channel_lookup_table.update(_LTE_RRC_V19_CHANNELS)
    elif ext_header_ver in (9, 12):
        channel_lookup_table.update(_LTE_RRC_V9_CHANNELS)
    else:
        channel_lookup_table.update(_LTE_RRC_V0_CHANNELS)

    gsmtap_channel_type = channel_lookup_table.get(channel_type)
    if gsmtap_channel_type is None:
        raise FramingError(
            'Unknown log type received for LOG_LTE_RRC_OTA_MSG_LOG_C version %d: %d'
            % (ext_header_ver, channel_type)
        )

    is_uplink = gsmtap_channel_type in _LTE_RRC_UPLINK_SUBTYPES
    return LteRrcFrame(
        ext_header_ver=ext_header_ver,
        channel_type=channel_type,
        gsmtap_channel_type=gsmtap_channel_type,
        payload=packet,
        is_uplink=is_uplink,
    )


def parse_lte_nas_ota(log_type, log_payload):
    """Parse and validate an unencrypted LTE NAS OTA log payload."""
    if len(log_payload) < 4:
        raise FramingError(
            'Truncated LTE NAS payload for log 0x%04x (%d bytes)'
            % (log_type, len(log_payload))
        )

    is_uplink = log_type in (
        LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,
        LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
    )
    return LteNasFrame(payload=log_payload[4:], is_uplink=is_uplink)


def parse_umts_nas_ota(log_payload):
    """Parse and validate a LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C (0x713a) payload."""
    if len(log_payload) < 5:
        raise FramingError(
            'Truncated LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C header (%d bytes)'
            % len(log_payload)
        )

    (is_uplink, length), signalling_message = (
        unpack('<BI', log_payload[:5]),
        log_payload[5:],
    )

    if len(signalling_message) < length:
        raise FramingError(
            'Truncated LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    return UmtsNasFrame(
        payload=signalling_message[:length],
        is_uplink=bool(is_uplink),
    )


class DplReassembler:
    """Per-IFname DPL fragment reassembler with strict IP length validation.

    Enforces contiguous ``frag_index`` ordering per IFname, drops and resets
    on sequence gaps/reordering/duplicates, validates IPv4 and IPv6 total
    lengths before trimming DPL padding, and suppresses cross-IFname duplicate
    deliveries of the same IP packet.
    """

    def __init__(self, dedup_window=32):
        # Keyed by IFname (uint16); each entry is
        # [reassembly_buf, seq_num, first_timestamp, expected_frag_index].
        self.buffers = {}
        self._seen_hashes = []
        self._dedup_window = dedup_window

    def reset(self, ifname=None):
        if ifname is None:
            self.buffers.clear()
            self._seen_hashes.clear()
        elif ifname in self.buffers:
            st = self.buffers[ifname]
            st[0] = bytearray()
            st[1] = None
            st[2] = 0
            st[3] = 0

    def process_fragment(self, log_payload, timestamp=0):
        """Feed one DPL log payload and return ``(timestamp, ip_bytes)`` or None."""
        # DPL header (8 bytes):
        #   [0-1] version/flags
        #   [2-3] IFname (DPL capture point inside the baseband)
        #   [4]   sequence number (per-IFname, wraps at 0xff)
        #   [5]   type field
        #   [6]   fragment index (0 = first fragment)
        #   [7]   flags (0x80 = last fragment)
        if len(log_payload) < 8:
            return None

        ifname = (log_payload[2] << 8) | log_payload[3]
        seq_num = log_payload[4]
        frag_index = log_payload[6]
        is_last = bool(log_payload[7] & 0x80)
        data = log_payload[8:]

        st = self.buffers.get(ifname)
        if st is None:
            st = [bytearray(), None, 0, 0]
            self.buffers[ifname] = st

        if frag_index == 0:
            st[0] = bytearray(data)
            st[1] = seq_num
            st[2] = timestamp
            st[3] = 1
        elif st[1] is not None and seq_num == st[1] and frag_index == st[3]:
            st[0].extend(data)
            st[3] += 1
        else:
            debug(
                '[DPL] Out-of-sequence fragment (ifname=0x%04x, seq=0x%02x, expected_seq=0x%02x, frag=%d, expected_frag=%d), dropping'
                % (
                    ifname,
                    seq_num,
                    st[1] if st[1] is not None else -1,
                    frag_index,
                    st[3],
                )
            )
            st[0] = bytearray()
            st[1] = None
            st[3] = 0
            return None

        if not is_last:
            return None

        packet = bytes(st[0])
        pkt_timestamp = st[2]
        st[0] = bytearray()
        st[1] = None
        st[3] = 0

        if len(packet) < 1:
            return None

        ip_version = (packet[0] >> 4) & 0xF
        if ip_version == 4 and len(packet) >= 20:
            ip_total_len = (packet[2] << 8) | packet[3]
            if 20 <= ip_total_len <= len(packet):
                packet = packet[:ip_total_len]
            else:
                debug(
                    '[DPL] Invalid or truncated IPv4 packet (ip_total_len=%d, actual=%d), dropping'
                    % (ip_total_len, len(packet))
                )
                return None
        elif ip_version == 6 and len(packet) >= 40:
            ip_payload_len = (packet[4] << 8) | packet[5]
            ip_total_len = ip_payload_len + 40
            if ip_total_len <= len(packet):
                packet = packet[:ip_total_len]
            else:
                debug(
                    '[DPL] Truncated IPv6 packet (ip_total_len=%d, actual=%d), dropping'
                    % (ip_total_len, len(packet))
                )
                return None
        else:
            debug(
                '[DPL] Reassembled packet not valid IP (first_byte=0x%02x)'
                % packet[0]
            )
            return None

        # Suppress duplicates arriving from a *different* capture point (IFname);
        # identical packets from the same IFname are genuine retransmissions.
        pkt_hash = hash(packet)
        for seen_hash, seen_ifname in self._seen_hashes:
            if seen_hash == pkt_hash and seen_ifname != ifname:
                return None
        self._seen_hashes.append((pkt_hash, ifname))
        if len(self._seen_hashes) > self._dedup_window:
            del self._seen_hashes[: self._dedup_window // 2]

        debug(
            '[DPL] IPv%d packet: %d bytes (ifname=0x%04x)'
            % (ip_version, len(packet), ifname)
        )
        return pkt_timestamp, packet


class PcapRecordWriter:
    """Thread-safe LINKTYPE_RAW PCAP writer enforcing PCAP_SNAPLEN (65535)."""

    def __init__(
        self,
        pcap_file,
        snaplen=PCAP_SNAPLEN,
        flush_record_interval=16,
        flush_time_interval_s=1.0,
    ):
        if snaplen <= 0 or snaplen > PCAP_SNAPLEN:
            raise ValueError(
                'PCAP snaplen %d must be between 1 and %d'
                % (snaplen, PCAP_SNAPLEN)
            )
        self.pcap_file = pcap_file
        self.snaplen = snaplen
        self.flush_record_interval = flush_record_interval
        self.flush_time_interval_s = flush_time_interval_s

        self._file_lock = Lock()
        self._closed = False
        self._records_since_flush = 0
        self._last_flush = 0.0

    @property
    def closed(self):
        return self._closed

    def _flush_locked(self, now=None):
        pcap_file = self.pcap_file
        if pcap_file is None or getattr(pcap_file, 'closed', False):
            return
        if hasattr(pcap_file, 'flush'):
            pcap_file.flush()
        self._records_since_flush = 0
        self._last_flush = monotonic() if now is None else now

    def _maybe_flush_locked(self):
        self._records_since_flush += 1
        now = monotonic()
        if (
            self._records_since_flush >= self.flush_record_interval
            or (now - self._last_flush) >= self.flush_time_interval_s
        ):
            self._flush_locked(now)

    def write_global_header(self):
        header = pack(
            '<IHHi4xII',
            PCAP_MAGIC,
            PCAP_VERSION_MAJOR,
            PCAP_VERSION_MINOR,
            0,  # Timezone
            self.snaplen,
            PCAP_LINKTYPE_RAW,
        )
        with self._file_lock:
            if self._closed:
                return
            self.pcap_file.write(header)
            self._flush_locked()
            # Keep _last_flush at 0.0 so the first captured packet also
            # flushes promptly.
            self._last_flush = 0.0

    def write_record(self, timestamp, packet):
        """Write a single PCAP record capped to ``self.snaplen``.

        Returns True on success (or when already closed), False on BrokenPipeError.
        """
        orig_len = len(packet)
        captured = packet[: self.snaplen]
        incl_len = len(captured)
        record = (
            pack(
                '<IIII',
                int(timestamp),
                int((timestamp * 1000000) % 1000000),
                incl_len,
                orig_len,
            )
            + captured
        )
        with self._file_lock:
            if self._closed:
                return True
            try:
                self.pcap_file.write(record)
                self._maybe_flush_locked()
            except BrokenPipeError:
                return False
        return True

    def flush(self):
        with self._file_lock:
            if self._closed:
                return
            try:
                self._flush_locked()
            except BrokenPipeError:
                pass

    def close(self):
        with self._file_lock:
            if self._closed:
                return
            self._closed = True
            pcap_file = self.pcap_file
            if pcap_file is None or getattr(pcap_file, 'closed', False):
                return
            try:
                if hasattr(pcap_file, 'flush'):
                    pcap_file.flush()
            except BrokenPipeError:
                pass
            finally:
                try:
                    pcap_file.close()
                except BrokenPipeError:
                    pass
