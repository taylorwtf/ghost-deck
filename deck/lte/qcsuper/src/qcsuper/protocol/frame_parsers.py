#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-

"""
Stateless, bounds-checked binary parsers for multi-RAT Qualcomm DIAG log frames.

Supported DIAG log types:
- WCDMA signalling messages (0x412F / WCDMA_SIGNALLING_MESSAGE)
- GSM RR signalling messages (0x512F / LOG_GSM_RR_SIGNALING_MESSAGE_C)
- GPRS MAC signalling messages (0x5226 / LOG_GPRS_MAC_SIGNALLING_MESSAGE_C)
- LTE RRC OTA signalling messages (0xB0C0 / LOG_LTE_RRC_OTA_MSG_LOG_C)
- UMTS NAS OTA messages (0x713A / LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C)
"""

from dataclasses import dataclass
from struct import calcsize, unpack, unpack_from
from typing import Optional

from .log_types import (
    BCCH,
    CCCH,
    LTE_UL_DCCH_NB,
    PACKET_CHANNEL_REQUEST,
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
    RRCLOG_SIG_UL_CCCH,
    RRCLOG_SIG_UL_DCCH,
)


class FrameParseError(ValueError):
    """Raised when a DIAG signalling log payload is truncated or malformed."""


@dataclass(frozen=True)
class WcdmaSignallingFrame:
    channel_type: int
    radio_bearer: int
    length: int
    is_uplink: bool
    payload: bytes
    has_explicit_arfcn_psc: bool = False
    arfcn: Optional[int] = None
    psc: Optional[int] = None


@dataclass(frozen=True)
class GsmRrSignallingFrame:
    raw_channel_type: int
    channel_type: int
    message_type: int
    length: int
    is_uplink: bool
    payload: bytes


@dataclass(frozen=True)
class GprsMacSignallingFrame:
    channel_type: int
    message_type: int
    length: int
    is_uplink: bool
    payload: bytes


@dataclass(frozen=True)
class LteRrcOtaFrame:
    ext_header_ver: int
    rrc_rel: int
    rrc_ver: int
    nc_rrc_rel: Optional[int]
    bearer_id: int
    phy_cellid: int
    freq: int
    sfn: int
    channel_type: int
    length: int
    payload: bytes
    has_sib_mask: bool = False
    sib_mask: Optional[int] = None


@dataclass(frozen=True)
class UmtsNasOtaFrame:
    is_uplink: bool
    length: int
    payload: bytes


_WCDMA_IGNORED_RAW_CHANNELS = (
    254,
    255,
    0x89,
    0xF0,
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
)

_WCDMA_IGNORED_STRIPPED_CHANNELS = (
    RRCLOG_EXTENSION_SIB,
    RRCLOG_SIB_CONTAINER,
)


def parse_wcdma_signalling_message(
    log_payload: bytes,
) -> Optional[WcdmaSignallingFrame]:
    """Parse a WCDMA_SIGNALLING_MESSAGE (0x412F) payload.

    Returns ``None`` for intentionally ignored MIB/extension/container frames,
    or raises ``FrameParseError`` if headers or payload are truncated.
    """
    if len(log_payload) < 4:
        raise FrameParseError(
            'Truncated WCDMA_SIGNALLING_MESSAGE header (%d bytes)'
            % len(log_payload)
        )

    channel_type, radio_bearer, length = unpack('<BBH', log_payload[:4])
    signalling_message = log_payload[4:]

    if channel_type in _WCDMA_IGNORED_RAW_CHANNELS:
        return None

    has_explicit_arfcn_psc = channel_type >= 0x80
    arfcn = None
    psc = None

    if has_explicit_arfcn_psc:
        if len(signalling_message) < 4:
            raise FrameParseError(
                'Truncated WCDMA_SIGNALLING_MESSAGE ARFCN/PSC header (%d bytes)'
                % len(log_payload)
            )
        arfcn, psc = unpack('<HH', signalling_message[:4])
        channel_type -= 0x80
        signalling_message = signalling_message[4:]

    if channel_type in _WCDMA_IGNORED_STRIPPED_CHANNELS:
        return None

    if len(signalling_message) < length:
        raise FrameParseError(
            'Truncated WCDMA_SIGNALLING_MESSAGE payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    is_uplink = channel_type in (
        RRCLOG_SIG_UL_CCCH,
        RRCLOG_SIG_UL_DCCH,
    )

    return WcdmaSignallingFrame(
        channel_type=channel_type,
        radio_bearer=radio_bearer,
        length=length,
        is_uplink=is_uplink,
        payload=bytes(signalling_message[:length]),
        has_explicit_arfcn_psc=has_explicit_arfcn_psc,
        arfcn=arfcn,
        psc=psc,
    )


def parse_gsm_rr_signalling_message(
    log_payload: bytes,
) -> GsmRrSignallingFrame:
    """Parse a LOG_GSM_RR_SIGNALING_MESSAGE_C (0x512F) payload.

    Strips the 1-byte L2 pseudo-length on BCCH/CCCH frames and raises
    ``FrameParseError`` if headers or payload are truncated.
    """
    if len(log_payload) < 3:
        raise FrameParseError(
            'Truncated LOG_GSM_RR_SIGNALING_MESSAGE_C header (%d bytes)'
            % len(log_payload)
        )

    raw_channel_type, message_type, length = unpack('<BBB', log_payload[:3])
    signalling_message = log_payload[3:]

    if len(signalling_message) < length:
        raise FrameParseError(
            'Truncated LOG_GSM_RR_SIGNALING_MESSAGE_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    payload = bytes(signalling_message[:length])
    is_uplink = not bool(raw_channel_type & 0x80)
    channel_type = raw_channel_type & 0x7F

    if channel_type in (BCCH, CCCH):
        if len(payload) < 2:
            raise FrameParseError(
                'Truncated GSM BCCH/CCCH payload (%d bytes)' % len(payload)
            )
        payload = payload[1:]

    return GsmRrSignallingFrame(
        raw_channel_type=raw_channel_type,
        channel_type=channel_type,
        message_type=message_type,
        length=length,
        is_uplink=is_uplink,
        payload=payload,
    )


def parse_gprs_mac_signalling_message(
    log_payload: bytes,
) -> Optional[GprsMacSignallingFrame]:
    """Parse a LOG_GPRS_MAC_SIGNALLING_MESSAGE_C (0x5226) payload.

    Returns ``None`` for internal PACKET_CHANNEL_REQUEST or channel 255 frames,
    or raises ``FrameParseError`` if headers or payload are truncated.
    """
    if len(log_payload) < 3:
        raise FrameParseError(
            'Truncated LOG_GPRS_MAC_SIGNALLING_MESSAGE_C header (%d bytes)'
            % len(log_payload)
        )

    channel_type, message_type, length = unpack('<BBB', log_payload[:3])
    signalling_message = log_payload[3:]

    if message_type == PACKET_CHANNEL_REQUEST:
        return None

    if len(signalling_message) < length:
        raise FrameParseError(
            'Truncated LOG_GPRS_MAC_SIGNALLING_MESSAGE_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    if channel_type == 255:
        return None

    is_uplink = not bool(channel_type & 0x80)

    return GprsMacSignallingFrame(
        channel_type=channel_type,
        message_type=message_type,
        length=length,
        is_uplink=is_uplink,
        payload=bytes(signalling_message[:length]),
    )


def parse_lte_rrc_ota_message(
    log_payload: bytes,
) -> Optional[LteRrcOtaFrame]:
    """Parse a LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0) payload.

    Handles base/extended headers across baseband versions (including post-NR
    v25+ headers), detects optional 4-byte SIB masks without false shifts on
    padded frames, normalizes NB-IoT channel IDs, and returns length-sliced
    payloads. Returns ``None`` for ignored MIB/extension frames (254, 255).
    """
    if len(log_payload) < 6:
        raise FrameParseError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C header (%d bytes)'
            % len(log_payload)
        )

    ext_header_ver, rrc_rel, rrc_ver, bearer_id, phy_cellid = unpack(
        '<BBBBH', log_payload[:6]
    )
    nc_rrc_rel = None
    ext_header = log_payload[6:]

    if ext_header_ver >= 25:  # Handle post-NR releases
        if len(log_payload) < 8:
            raise FrameParseError(
                'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C v%d header (%d bytes)'
                % (ext_header_ver, len(log_payload))
            )

        (
            ext_header_ver,
            rrc_rel,
            rrc_ver,
            nc_rrc_rel,
            bearer_id,
            phy_cellid,
        ) = unpack('<BBBHBH', log_payload[:8])
        ext_header = log_payload[8:]

    freq_type = 'H' if ext_header_ver < 8 else 'I'

    base_header_spec = '<' + freq_type + 'HBH'
    base_header_size = calcsize(base_header_spec)
    if len(ext_header) < base_header_size:
        raise FrameParseError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C extended header (%d bytes)'
            % len(log_payload)
        )

    sib_header_spec = '<' + freq_type + 'HBIH'
    sib_header_size = calcsize(sib_header_spec)

    base_len = unpack_from('<H', ext_header, base_header_size - 2)[0]
    avail_base = len(ext_header) - base_header_size

    has_sib_mask = False
    if base_len != avail_base and len(ext_header) >= sib_header_size:
        sib_len = unpack_from('<H', ext_header, sib_header_size - 2)[0]
        avail_sib = len(ext_header) - sib_header_size
        if sib_len == avail_sib or (
            (base_len == 0 or base_len > avail_base)
            and sib_len <= avail_sib
        ):
            has_sib_mask = True

    if has_sib_mask:
        freq, sfn, channel_type, sib_mask, length = unpack_from(
            sib_header_spec, ext_header
        )
        packet = ext_header[sib_header_size:]
    else:
        freq, sfn, channel_type, length = unpack_from(
            base_header_spec, ext_header
        )
        sib_mask = None
        packet = ext_header[base_header_size:]

    if len(packet) < length:
        raise FrameParseError(
            'Truncated LOG_LTE_RRC_OTA_MSG_LOG_C payload (declared %d bytes, got %d)'
            % (length, len(packet))
        )

    if channel_type in (254, 255):
        return None

    if LTE_UL_DCCH_NB < channel_type <= LTE_UL_DCCH_NB + 9:
        channel_type -= 9

    return LteRrcOtaFrame(
        ext_header_ver=ext_header_ver,
        rrc_rel=rrc_rel,
        rrc_ver=rrc_ver,
        nc_rrc_rel=nc_rrc_rel,
        bearer_id=bearer_id,
        phy_cellid=phy_cellid,
        freq=freq,
        sfn=sfn,
        channel_type=channel_type,
        length=length,
        payload=bytes(packet[:length]),
        has_sib_mask=has_sib_mask,
        sib_mask=sib_mask,
    )


def parse_umts_nas_ota_message(log_payload: bytes) -> UmtsNasOtaFrame:
    """Parse a LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C (0x713A) payload."""
    if len(log_payload) < 5:
        raise FrameParseError(
            'Truncated LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C header (%d bytes)'
            % len(log_payload)
        )

    raw_is_uplink, length = unpack('<BI', log_payload[:5])
    signalling_message = log_payload[5:]

    if len(signalling_message) < length:
        raise FrameParseError(
            'Truncated LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C payload (declared %d bytes, got %d)'
            % (length, len(signalling_message))
        )

    return UmtsNasOtaFrame(
        is_uplink=bool(raw_is_uplink),
        length=length,
        payload=bytes(signalling_message[:length]),
    )
