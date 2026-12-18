#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
"""
Centralized DIAG frame and signalling log bounds validator.

Validates raw DIAG_LOG_F and DIAG_MULTI_RADIO_CMD_F (0x98) framing as well as
header and payload bounds for common 2G/3G/4G/5G signalling logs before
dispatch or parsing, preventing unhandled struct.error or IndexError crashes.
"""

from collections import namedtuple
from logging import warning
from struct import calcsize, unpack_from

from .log_types import (
    LOG_GPRS_MAC_SIGNALLING_MESSAGE_C,
    LOG_GSM_RR_SIGNALING_MESSAGE_C,
    LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
    LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
    LOG_LTE_NAS_ESM_OTA_IN_MSG_LOG_C,
    LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,
    LOG_LTE_RRC_OTA_MSG_LOG_C,
    LOG_NR_RRC_OTA_MSG_LOG_C,
    LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
    WCDMA_SIGNALLING_MESSAGE,
)

MAX_MULTI_RADIO_DEPTH = 4

DIAG_LOG_F_OUTER_HDR_FMT = '<BH'
DIAG_LOG_F_OUTER_HDR_SIZE = calcsize(DIAG_LOG_F_OUTER_HDR_FMT)  # 3 bytes

DIAG_LOG_F_INNER_HDR_FMT = '<HHQ'
DIAG_LOG_F_INNER_HDR_SIZE = calcsize(DIAG_LOG_F_INNER_HDR_FMT)  # 12 bytes

MULTI_RADIO_HDR_FMT = '<BHI'
MULTI_RADIO_HDR_SIZE = calcsize(MULTI_RADIO_HDR_FMT)  # 7 bytes
MULTI_RADIO_MIN_PAYLOAD_SIZE = MULTI_RADIO_HDR_SIZE + 1  # 8 bytes

WCDMA_IGNORED_CHANNEL_TYPES = (
    254,
    255,
    0x89,
    0xF0,
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
)

LTE_NAS_LOG_TYPES = (
    LOG_LTE_NAS_ESM_OTA_IN_MSG_LOG_C,
    LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,
    LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
    LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
)

ValidationResult = namedtuple('ValidationResult', ['valid', 'reason', 'data'])


def log_validation_warning(stage, reason, **context):
    """Emit a structured warning when dropping an invalid DIAG frame."""
    ctx_parts = [f'{k}={v}' for k, v in context.items()]
    ctx_str = ', '.join(ctx_parts)
    if ctx_str:
        warning(
            '[DIAG validator] Dropping %s (%s): %s', stage, ctx_str, reason
        )
    else:
        warning('[DIAG validator] Dropping %s: %s', stage, reason)


def validate_unframed_diag_packet(unframed_diag_packet):
    """Validate that an unframed DIAG packet is non-empty bytes-like."""
    if not unframed_diag_packet or len(unframed_diag_packet) < 1:
        return ValidationResult(False, 'empty DIAG packet', None)
    return ValidationResult(
        True,
        None,
        (unframed_diag_packet[0], unframed_diag_packet[1:]),
    )


def validate_diag_log_f(payload):
    """
    Validate and unpack a DIAG_LOG_F (0x10) payload.

    Returns ValidationResult with data=(log_type, log_payload, log_header)
    when valid.
    """
    if len(payload) < DIAG_LOG_F_OUTER_HDR_SIZE:
        return ValidationResult(
            False,
            f'DIAG_LOG_F outer header truncated ({len(payload)} < '
            f'{DIAG_LOG_F_OUTER_HDR_SIZE})',
            None,
        )

    inner_log_packet = payload[DIAG_LOG_F_OUTER_HDR_SIZE:]
    if len(inner_log_packet) < DIAG_LOG_F_INNER_HDR_SIZE:
        return ValidationResult(
            False,
            f'DIAG_LOG_F inner header truncated ({len(inner_log_packet)} < '
            f'{DIAG_LOG_F_INNER_HDR_SIZE})',
            None,
        )

    _log_inner_length, log_type, _log_time = unpack_from(
        DIAG_LOG_F_INNER_HDR_FMT, inner_log_packet
    )
    log_header = inner_log_packet[:DIAG_LOG_F_INNER_HDR_SIZE]
    log_payload = inner_log_packet[DIAG_LOG_F_INNER_HDR_SIZE:]

    return ValidationResult(True, None, (log_type, log_payload, log_header))


def validate_multi_radio_cmd(
    payload, depth=0, max_depth=MAX_MULTI_RADIO_DEPTH
):
    """
    Validate and unpack a DIAG_MULTI_RADIO_CMD_F (0x98) payload.

    Layout of payload (after 0x98 opcode):
      - version: uint8  (1 byte)
      - proc_id: uint16 (2 bytes)
      - sub_id:  uint32 (4 bytes)
      - inner_packet: >= 1 byte

    Returns ValidationResult with data=(version, proc_id, sub_id, inner_packet)
    when valid.
    """
    if depth >= max_depth:
        return ValidationResult(
            False,
            f'DIAG_MULTI_RADIO_CMD_F recursion depth {depth} exceeds limit '
            f'{max_depth}',
            None,
        )

    if len(payload) < MULTI_RADIO_MIN_PAYLOAD_SIZE:
        return ValidationResult(
            False,
            f'DIAG_MULTI_RADIO_CMD_F payload truncated ({len(payload)} < '
            f'{MULTI_RADIO_MIN_PAYLOAD_SIZE})',
            None,
        )

    version, proc_id, sub_id = unpack_from(MULTI_RADIO_HDR_FMT, payload)
    inner_packet = payload[MULTI_RADIO_HDR_SIZE:]

    return ValidationResult(
        True, None, (version, proc_id, sub_id, inner_packet)
    )


def _validate_wcdma_signalling(log_payload):
    if len(log_payload) < 4:
        return ValidationResult(
            False,
            f'WCDMA_SIGNALLING_MESSAGE header truncated '
            f'({len(log_payload)} < 4)',
            None,
        )

    channel_type, radio_bearer, length = unpack_from('<BBH', log_payload)
    signalling_message = log_payload[4:]

    if channel_type in WCDMA_IGNORED_CHANNEL_TYPES:
        return ValidationResult(
            True,
            None,
            {
                'ignored': True,
                'channel_type': channel_type,
                'radio_bearer': radio_bearer,
                'length': length,
                'packet': b'',
            },
        )

    if channel_type >= 0x80:
        if len(signalling_message) < 4:
            return ValidationResult(
                False,
                f'WCDMA_SIGNALLING_MESSAGE explicit ARFCN/PSC header '
                f'truncated ({len(signalling_message)} < 4)',
                None,
            )
        channel_type -= 0x80
        signalling_message = signalling_message[4:]

    if len(signalling_message) < length:
        return ValidationResult(
            False,
            f'WCDMA_SIGNALLING_MESSAGE payload truncated '
            f'({len(signalling_message)} < {length})',
            None,
        )

    return ValidationResult(
        True,
        None,
        {
            'ignored': False,
            'channel_type': channel_type,
            'radio_bearer': radio_bearer,
            'length': length,
            'packet': signalling_message[:length],
        },
    )


def _validate_gsm_or_gprs_signalling(log_payload, name):
    if len(log_payload) < 3:
        return ValidationResult(
            False,
            f'{name} header truncated ({len(log_payload)} < 3)',
            None,
        )

    channel_type, message_type, length = unpack_from('<BBB', log_payload)
    signalling_message = log_payload[3:]

    if len(signalling_message) < length:
        return ValidationResult(
            False,
            f'{name} payload truncated ({len(signalling_message)} < {length})',
            None,
        )

    return ValidationResult(
        True,
        None,
        {
            'channel_type': channel_type,
            'message_type': message_type,
            'length': length,
            'packet': signalling_message[:length],
        },
    )


def _validate_lte_rrc_ota(log_payload):
    if len(log_payload) < 6:
        return ValidationResult(
            False,
            f'LOG_LTE_RRC_OTA_MSG_LOG_C base header truncated '
            f'({len(log_payload)} < 6)',
            None,
        )

    ext_header_ver = log_payload[0]
    if ext_header_ver >= 25:
        if len(log_payload) < 8:
            return ValidationResult(
                False,
                f'LOG_LTE_RRC_OTA_MSG_LOG_C v25+ base header truncated '
                f'({len(log_payload)} < 8)',
                None,
            )
        (
            ext_header_ver,
            rrc_rel,
            rrc_ver,
            _nc_rrc_rel,
            bearer_id,
            phy_cellid,
        ) = unpack_from('<BBBHBH', log_payload)
        ext_header = log_payload[8:]
    else:
        ext_header_ver, rrc_rel, rrc_ver, bearer_id, phy_cellid = unpack_from(
            '<BBBBH', log_payload
        )
        ext_header = log_payload[6:]

    freq_type = 'H' if ext_header_ver < 8 else 'I'
    base_spec = '<' + freq_type + 'HBH'
    sib_spec = '<' + freq_type + 'HB4xH'
    base_size = calcsize(base_spec)
    sib_size = calcsize(sib_spec)

    if len(ext_header) < base_size:
        return ValidationResult(
            False,
            f'LOG_LTE_RRC_OTA_MSG_LOG_C extended header truncated '
            f'({len(ext_header)} < {base_size})',
            None,
        )

    no_sib_len = unpack_from('<H', ext_header, base_size - 2)[0]
    rem_no_sib = len(ext_header) - base_size

    if no_sib_len == rem_no_sib:
        header_spec = base_spec
    elif len(ext_header) >= sib_size:
        sib_len = unpack_from('<H', ext_header, sib_size - 2)[0]
        rem_sib = len(ext_header) - sib_size
        if sib_len == rem_sib:
            header_spec = sib_spec
        elif sib_len <= rem_sib and (
            no_sib_len == 0 or no_sib_len > rem_no_sib
        ):
            header_spec = sib_spec
        elif 0 < no_sib_len <= rem_no_sib:
            header_spec = base_spec
        elif sib_len <= rem_sib:
            header_spec = sib_spec
        else:
            return ValidationResult(
                False,
                f'LOG_LTE_RRC_OTA_MSG_LOG_C payload truncated '
                f'(declared={no_sib_len}/{sib_len}, '
                f'available={rem_no_sib}/{rem_sib})',
                None,
            )
    else:
        if no_sib_len <= rem_no_sib:
            header_spec = base_spec
        else:
            return ValidationResult(
                False,
                f'LOG_LTE_RRC_OTA_MSG_LOG_C payload truncated '
                f'({rem_no_sib} < {no_sib_len})',
                None,
            )

    header_size = calcsize(header_spec)
    freq, sfn, channel_type, length = unpack_from(header_spec, ext_header)
    raw_packet = ext_header[header_size:]

    if len(raw_packet) < length:
        return ValidationResult(
            False,
            f'LOG_LTE_RRC_OTA_MSG_LOG_C payload truncated '
            f'({len(raw_packet)} < {length})',
            None,
        )

    return ValidationResult(
        True,
        None,
        {
            'ext_header_ver': ext_header_ver,
            'rrc_rel': rrc_rel,
            'rrc_ver': rrc_ver,
            'bearer_id': bearer_id,
            'phy_cellid': phy_cellid,
            'freq': freq,
            'sfn': sfn,
            'channel_type': channel_type,
            'length': length,
            'packet': raw_packet[:length],
        },
    )


def _validate_lte_nas(log_payload):
    if len(log_payload) < 4:
        return ValidationResult(
            False,
            f'LTE NAS header truncated ({len(log_payload)} < 4)',
            None,
        )

    ext_header_ver, rrc_rel, rrc_ver_minor, rrc_ver_major = unpack_from(
        '<BBBB', log_payload
    )
    return ValidationResult(
        True,
        None,
        {
            'ext_header_ver': ext_header_ver,
            'rrc_rel': rrc_rel,
            'rrc_ver_minor': rrc_ver_minor,
            'rrc_ver_major': rrc_ver_major,
            'signalling_message': log_payload[4:],
        },
    )


def _validate_umts_nas(log_payload):
    if len(log_payload) < 5:
        return ValidationResult(
            False,
            f'LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C header truncated '
            f'({len(log_payload)} < 5)',
            None,
        )

    is_uplink, length = unpack_from('<BI', log_payload)
    signalling_message = log_payload[5:]

    if len(signalling_message) < length:
        return ValidationResult(
            False,
            f'LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C payload truncated '
            f'({len(signalling_message)} < {length})',
            None,
        )

    return ValidationResult(
        True,
        None,
        {
            'is_uplink': bool(is_uplink),
            'length': length,
            'packet': signalling_message[:length],
        },
    )


def _validate_nr_rrc(log_payload):
    if len(log_payload) < 1:
        return ValidationResult(
            False,
            'LOG_NR_RRC_OTA_MSG_LOG_C payload empty',
            None,
        )
    return ValidationResult(True, None, {'packet': log_payload})


def validate_and_parse_signalling_log(log_type, log_payload):
    """
    Validate header and payload bounds for common signalling log types.

    Non-signalling log types (e.g. DPL user-plane or vendor-specific logs)
    pass through unchanged with data=None.
    """
    if log_type == WCDMA_SIGNALLING_MESSAGE:
        return _validate_wcdma_signalling(log_payload)

    if log_type == LOG_GSM_RR_SIGNALING_MESSAGE_C:
        return _validate_gsm_or_gprs_signalling(
            log_payload, 'LOG_GSM_RR_SIGNALING_MESSAGE_C'
        )

    if log_type == LOG_GPRS_MAC_SIGNALLING_MESSAGE_C:
        return _validate_gsm_or_gprs_signalling(
            log_payload, 'LOG_GPRS_MAC_SIGNALLING_MESSAGE_C'
        )

    if log_type == LOG_LTE_RRC_OTA_MSG_LOG_C:
        return _validate_lte_rrc_ota(log_payload)

    if log_type in LTE_NAS_LOG_TYPES:
        return _validate_lte_nas(log_payload)

    if log_type == LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C:
        return _validate_umts_nas(log_payload)

    if log_type == LOG_NR_RRC_OTA_MSG_LOG_C:
        return _validate_nr_rrc(log_payload)

    return ValidationResult(True, None, None)
