#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
"""Shared timestamp conversion and replay validation helpers for QCSuper."""

import math
import os
from struct import unpack

QC_EPOCH = 315964800  # 1980-01-06 00:00:00 UTC (GPS epoch)
GPS_UTC_LEAP_SECONDS = 18  # GPS - UTC leap seconds since 2017-01-01
ENV_GPS_UTC_LEAP_SECONDS = 'DECK_GPS_UTC_LEAP_SECONDS'

PCAP_TIMESTAMP_MIN = 0
PCAP_TIMESTAMP_MAX = 0xFFFFFFFF


def get_gps_utc_leap_seconds():
    """Return configured GPS-UTC leap seconds, honoring DECK_GPS_UTC_LEAP_SECONDS."""
    raw = os.environ.get(ENV_GPS_UTC_LEAP_SECONDS)
    if raw is not None and raw.strip() != '':
        try:
            val = float(raw)
            if math.isfinite(val):
                return int(val) if val.is_integer() else val
        except ValueError:
            pass
    return GPS_UTC_LEAP_SECONDS


def diag_qword_to_utc(log_time, leap_seconds=None):
    """Convert a Qualcomm DIAG QWORD timestamp to a UTC Unix timestamp."""
    leap = get_gps_utc_leap_seconds() if leap_seconds is None else leap_seconds
    return (
        (log_time >> 20) / 50.0
        + QC_EPOCH
        - leap
        + (log_time & 0xFFFFF) / (0x100000 * 50.0)
    )


def is_valid_number(value):
    """Return True if value is a finite int or float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def is_valid_timestamp(
    timestamp, min_value=PCAP_TIMESTAMP_MIN, max_value=PCAP_TIMESTAMP_MAX
):
    """Return True if timestamp is a finite non-boolean number in [min_value, max_value]."""
    if not is_valid_number(timestamp):
        return False
    return min_value <= timestamp <= max_value


def is_valid_log_type(log_type):
    """Return True if log_type is a non-boolean 16-bit unsigned integer."""
    if isinstance(log_type, bool) or not isinstance(log_type, int):
        return False
    return 0 <= log_type <= 0xFFFF


_UNSET = object()


def validate_dlf_header(
    log_header, expected_total_length=_UNSET, expected_log_type=_UNSET
):
    """Validate a 12-byte DLF header and optional total length / log_type match.

    Returns ``(True, (log_length, header_log_type, log_time), None)`` on success,
    or ``(False, None, reason)`` on failure.
    """
    if not isinstance(log_header, (bytes, bytearray, memoryview)):
        return False, None, 'DLF header is not bytes-like'

    if len(log_header) < 12:
        return (
            False,
            None,
            'invalid DLF header length %d (expected 12)' % len(log_header),
        )

    header_bytes = bytes(log_header[:12])
    log_length, header_log_type, log_time = unpack('<HHQ', header_bytes)

    if log_length < 12:
        return (
            False,
            None,
            'invalid DLF record length %d (< 12)' % log_length,
        )

    if (
        expected_total_length is not _UNSET
        and expected_total_length is not None
        and log_length != expected_total_length
    ):
        return (
            False,
            None,
            'DLF header indicates size %d instead of %d'
            % (log_length, expected_total_length),
        )

    if expected_log_type is not _UNSET:
        if not is_valid_log_type(expected_log_type):
            return (
                False,
                None,
                'invalid log_type %r (expected non-boolean uint16 int)'
                % (expected_log_type,),
            )
        if expected_log_type != header_log_type:
            return (
                False,
                None,
                'log_type 0x%04x does not match DLF header log_type 0x%04x'
                % (expected_log_type, header_log_type),
            )

    return True, (log_length, header_log_type, log_time), None
