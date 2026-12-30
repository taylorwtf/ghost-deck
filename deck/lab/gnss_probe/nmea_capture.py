#!/usr/bin/env python3
"""POSIX termios NMEA-0183 and optional UBX NAV-PVT serial GNSS capture.

Pure Python 3 standard library (``termios``, ``select``, ``struct``, ``os``).
Enforces:
- Strict NMEA-0183 XOR checksum verification (GGA, GSV, RMC across all talkers)
- Optional UBX ``NAV-PVT`` (class 0x01, id 0x07) Fletcher-8 verification & decode
- ZERO-MOCK: invalid fixes or absent hardware yield ``STANDBY_*`` with ``None``
  coordinates and zero rows appended to ``gnss_lab.jsonl``
- SELF-HEALING: clean FD close on USB disconnect / ``OSError`` / EOF, explicit
  transition to ``STANDBY_NO_USB_SERIAL``, capped exponential backoff, and clean
  ``SIGTERM`` / ``SIGINT`` shutdown.
"""

from __future__ import annotations

import errno
import math
import os
import select
import signal
import struct
import sys
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gnss_probe import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_JSONL_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_STATUS_PATH,
    STATE_LIVE_USB_NMEA,
    STATE_LIVE_USB_UBX,
    STATE_STANDBY_NO_FIX,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_USB_PERM_DENIED,
)
from deck.lab.gnss_probe.io_utils import (
    append_jsonl,
    measure_pipeline_rss_mb,
    utc_iso,
    write_json_atomic,
)

# Common POSIX termios baud rate constants
BAUD_MAP: Dict[int, int] = {
    4800: termios.B4800,
    9600: termios.B9600,
    19200: termios.B19200,
    38400: termios.B38400,
    57600: termios.B57600,
    115200: termios.B115200,
}

# UBX protocol constants (NAV-PVT, NAV-SAT, NAV-SVINFO)
UBX_SYNC_1 = 0xB5
UBX_SYNC_2 = 0x62
UBX_CLASS_NAV = 0x01
UBX_ID_NAV_PVT = 0x07
UBX_ID_NAV_SVINFO = 0x30
UBX_ID_NAV_SAT = 0x35
UBX_NAV_PVT_LEN = 92
UBX_MAX_PAYLOAD_LEN = 4096
NMEA_MAX_LINE_LEN = 512

DISCONNECT_ERRNOS = frozenset(
    {
        errno.EIO,
        errno.ENODEV,
        errno.ENXIO,
        errno.EBADF,
        errno.EPIPE,
        errno.ESHUTDOWN if hasattr(errno, "ESHUTDOWN") else errno.EIO,
    }
)


# ---------------------------------------------------------------------------
# NMEA-0183 checksum and sentence parsers
# ---------------------------------------------------------------------------


def compute_nmea_checksum(body: str) -> int:
    """Compute 8-bit XOR checksum of NMEA sentence body (between ``$`` and ``*``)."""
    csum = 0
    for ch in body:
        csum ^= ord(ch)
    return csum


def verify_nmea_checksum(sentence: str) -> Tuple[bool, Optional[str]]:
    """Verify NMEA-0183 ``$...*HH`` checksum.

    Returns ``(True, body)`` if valid, or ``(False, None)`` if malformed/corrupt.
    """
    if not sentence:
        return False, None
    s = sentence.strip()
    if not s.startswith("$") or "*" not in s:
        return False, None
    star_idx = s.rfind("*")
    if star_idx <= 1 or star_idx + 3 != len(s):
        return False, None
    body = s[1:star_idx]
    hex_str = s[star_idx + 1 :]
    if "$" in body or "*" in body:
        return False, None
    try:
        expected = int(hex_str, 16)
    except ValueError:
        return False, None
    if compute_nmea_checksum(body) != expected:
        return False, None
    return True, body


def _parse_nmea_coord(raw: str, hemi: str, is_lon: bool) -> Optional[float]:
    """Convert NMEA DDMM.MMMM (lat) or DDDMM.MMMM (lon) + hemisphere to decimal degrees."""
    if not raw or not hemi:
        return None
    hemi_u = hemi.strip().upper()
    if is_lon:
        if hemi_u not in ("E", "W"):
            return None
        deg_digits = 3
        max_abs = 180.0
    else:
        if hemi_u not in ("N", "S"):
            return None
        deg_digits = 2
        max_abs = 90.0

    raw_s = raw.strip()
    if len(raw_s) < deg_digits + 2:
        return None
    try:
        deg = int(raw_s[:deg_digits])
        minutes = float(raw_s[deg_digits:])
    except ValueError:
        return None
    if deg < 0 or not math.isfinite(minutes) or minutes < 0.0 or minutes >= 60.0:
        return None
    val = deg + (minutes / 60.0)
    if hemi_u in ("S", "W"):
        val = -val
    if not math.isfinite(val) or abs(val) > max_abs:
        return None
    return round(val, 7)


def _safe_int(val: str) -> Optional[int]:
    s = val.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _safe_float(val: str) -> Optional[float]:
    s = val.strip()
    if not s:
        return None
    try:
        fval = float(s)
    except ValueError:
        return None
    if not math.isfinite(fval):
        return None
    return fval


def _format_nmea_utc_time(raw_time: str) -> Optional[str]:
    """Parse NMEA ``HHMMSS[.ss]`` into ``HH:MM:SS`` (preserving fractional if needed)."""
    s = raw_time.strip()
    if len(s) < 6 or not s[:6].isdigit():
        return None
    hh, mm, ss = int(s[0:2]), int(s[2:4]), int(s[4:6])
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 60):
        return None
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _format_nmea_utc_date(raw_date: str) -> Optional[str]:
    """Parse NMEA ``DDMMYY`` into ``YYYY-MM-DD`` (2000-2099 epoch)."""
    s = raw_date.strip()
    if len(s) != 6 or not s.isdigit():
        return None
    dd, mm, yy = int(s[0:2]), int(s[2:4]), int(s[4:6])
    if not (1 <= dd <= 31 and 1 <= mm <= 12):
        return None
    year = 2000 + yy
    return f"{year:04d}-{mm:02d}-{dd:02d}"


def parse_gga(sentence: str) -> Optional[Dict[str, Any]]:
    """Parse a checksum-verified NMEA ``$xxGGA`` sentence.

    Enforces ZERO-MOCK: when ``fix_quality == 0``, ``lat``, ``lon``, and ``alt``
    are explicitly ``None``.
    """
    ok, body = verify_nmea_checksum(sentence)
    if not ok or body is None:
        return None
    fields = body.split(",")
    if len(fields) < 10:
        return None
    sentence_id = fields[0]
    if len(sentence_id) < 5 or not sentence_id.endswith("GGA"):
        return None

    talker = sentence_id[:-3]
    utc_hms = _format_nmea_utc_time(fields[1])
    fix_quality = _safe_int(fields[6])
    if fix_quality is None:
        fix_quality = 0
    sats = _safe_int(fields[7])
    hdop = _safe_float(fields[8])

    if fix_quality >= 1:
        lat = _parse_nmea_coord(fields[2], fields[3], is_lon=False)
        lon = _parse_nmea_coord(fields[4], fields[5], is_lon=True)
        alt = _safe_float(fields[9])
        fix_valid = lat is not None and lon is not None
    else:
        lat = None
        lon = None
        alt = None
        fix_valid = False

    return {
        "sentence": "GGA",
        "talker": talker,
        "utc_hms": utc_hms,
        "fix_quality": fix_quality,
        "fix_valid": fix_valid,
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "sats": sats,
        "hdop": hdop,
    }


def parse_gsv(sentence: str) -> Optional[Dict[str, Any]]:
    """Parse a checksum-verified NMEA ``$xxGSV`` sentence for per-SV C/N0 telemetry."""
    ok, body = verify_nmea_checksum(sentence)
    if not ok or body is None:
        return None
    fields = body.split(",")
    if len(fields) < 4:
        return None
    sentence_id = fields[0]
    if len(sentence_id) < 5 or not sentence_id.endswith("GSV"):
        return None

    talker = sentence_id[:-3]
    total_msgs = _safe_int(fields[1])
    msg_num = _safe_int(fields[2])
    sats_in_view = _safe_int(fields[3])
    if total_msgs is None or msg_num is None or total_msgs < 1 or msg_num < 1:
        return None

    satellites: List[Dict[str, Optional[int]]] = []
    # Up to 4 satellites per GSV sentence, each 4 fields: PRN, elev, azim, C/N0 (dB-Hz)
    sv_fields = fields[4:]
    # Strip trailing NMEA 4.10 signal ID field if present (leaves multiple of 4)
    sv_count = len(sv_fields) // 4
    for idx in range(sv_count):
        base = idx * 4
        prn = _safe_int(sv_fields[base])
        elev = _safe_int(sv_fields[base + 1])
        azim = _safe_int(sv_fields[base + 2])
        cn0 = _safe_int(sv_fields[base + 3])
        if prn is None and elev is None and azim is None and cn0 is None:
            continue
        satellites.append(
            {
                "prn": prn,
                "elev": elev,
                "azim": azim,
                "cn0": cn0,
            }
        )

    return {
        "sentence": "GSV",
        "talker": talker,
        "total_msgs": total_msgs,
        "msg_num": msg_num,
        "sats_in_view": sats_in_view,
        "satellites": satellites,
    }


def parse_rmc(sentence: str) -> Optional[Dict[str, Any]]:
    """Parse a checksum-verified NMEA ``$xxRMC`` sentence (validity flag + UTC time)."""
    ok, body = verify_nmea_checksum(sentence)
    if not ok or body is None:
        return None
    fields = body.split(",")
    if len(fields) < 10:
        return None
    sentence_id = fields[0]
    if len(sentence_id) < 5 or not sentence_id.endswith("RMC"):
        return None

    talker = sentence_id[:-3]
    utc_hms = _format_nmea_utc_time(fields[1])
    status = fields[2].strip().upper()
    valid = status == "A"
    utc_date = _format_nmea_utc_date(fields[9])
    utc_time = f"{utc_date}T{utc_hms}Z" if (utc_date and utc_hms) else None

    if valid:
        lat = _parse_nmea_coord(fields[3], fields[4], is_lon=False)
        lon = _parse_nmea_coord(fields[5], fields[6], is_lon=True)
        speed_knots = _safe_float(fields[7])
        speed_mps = round(speed_knots * 0.514444, 3) if speed_knots is not None else None
        course_deg = _safe_float(fields[8])
        fix_valid = lat is not None and lon is not None
    else:
        lat = None
        lon = None
        speed_mps = None
        course_deg = None
        fix_valid = False

    return {
        "sentence": "RMC",
        "talker": talker,
        "status": status or "V",
        "fix_valid": fix_valid,
        "utc_hms": utc_hms,
        "utc_date": utc_date,
        "utc_time": utc_time,
        "lat": lat,
        "lon": lon,
        "speed_mps": speed_mps,
        "course_deg": course_deg,
    }


# ---------------------------------------------------------------------------
# Optional UBX NAV-PVT binary frame detection and parsing
# ---------------------------------------------------------------------------


def ubx_checksum(class_id_len_payload: bytes) -> Tuple[int, int]:
    """Compute UBX 8-bit Fletcher checksum ``(CK_A, CK_B)``."""
    ck_a = 0
    ck_b = 0
    for b in class_id_len_payload:
        ck_a = (ck_a + b) & 0xFF
        ck_b = (ck_b + ck_a) & 0xFF
    return ck_a, ck_b


def build_ubx_frame(msg_class: int, msg_id: int, payload: bytes) -> bytes:
    """Construct a checksummed UBX binary frame (useful for protocol tests)."""
    header = struct.pack("<BBH", msg_class, msg_id, len(payload))
    ck_a, ck_b = ubx_checksum(header + payload)
    return bytes([UBX_SYNC_1, UBX_SYNC_2]) + header + payload + bytes([ck_a, ck_b])


def parse_ubx_nav_pvt(frame: bytes) -> Optional[Dict[str, Any]]:
    """Verify and decode a complete UBX ``NAV-PVT`` frame (92-byte payload)."""
    expected_total = 2 + 4 + UBX_NAV_PVT_LEN + 2  # 100 bytes
    if len(frame) < expected_total:
        return None
    if frame[0] != UBX_SYNC_1 or frame[1] != UBX_SYNC_2:
        return None
    msg_class, msg_id, payload_len = struct.unpack_from("<BBH", frame, 2)
    if msg_class != UBX_CLASS_NAV or msg_id != UBX_ID_NAV_PVT:
        return None
    if payload_len != UBX_NAV_PVT_LEN or len(frame) < 6 + payload_len + 2:
        return None

    body = frame[2 : 6 + payload_len]
    ck_a, ck_b = ubx_checksum(body)
    if frame[6 + payload_len] != ck_a or frame[7 + payload_len] != ck_b:
        return None

    payload = frame[6 : 6 + payload_len]
    # NAV-PVT layout (u-blox 8/9/10 interface description):
    # 0..3: iTOW (U4), 4..5: year (U2), 6: month (U1), 7: day (U1),
    # 8: hour (U1), 9: min (U1), 10: sec (U1), 11: valid (X1),
    # 20: fixType (U1), 21: flags (X1), 23: numSV (U1),
    # 24..27: lon (I4, 1e-7 deg), 28..31: lat (I4, 1e-7 deg),
    # 32..35: height (I4, mm), 36..39: hMSL (I4, mm)
    year, month, day, hour, minute, sec = struct.unpack_from("<HBBBBB", payload, 4)
    fix_type = payload[20]
    flags = payload[21]
    gnss_fix_ok = bool(flags & 0x01)
    num_sv = payload[23]
    lon_1e7, lat_1e7, _height_mm, hmsl_mm = struct.unpack_from("<iiii", payload, 24)

    utc_time: Optional[str] = None
    if 2000 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31:
        if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= sec <= 60:
            utc_time = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}Z"

    fix_valid = gnss_fix_ok and fix_type in (2, 3, 4)
    if fix_valid:
        lat = round(lat_1e7 * 1e-7, 7)
        lon = round(lon_1e7 * 1e-7, 7)
        alt = round(hmsl_mm / 1000.0, 3) if fix_type in (3, 4) else None
    else:
        lat = None
        lon = None
        alt = None

    return {
        "protocol": "UBX_NAV_PVT",
        "fix_type": fix_type,
        "fix_valid": fix_valid,
        "utc_time": utc_time,
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "sats": num_sv,
    }


def _verify_ubx_frame(
    frame: bytes, expected_class: int, expected_id: int
) -> Optional[bytes]:
    """Verify UBX sync, class/id, length, and Fletcher-8 checksum; return payload."""
    if len(frame) < 8:
        return None
    if frame[0] != UBX_SYNC_1 or frame[1] != UBX_SYNC_2:
        return None
    msg_class, msg_id, payload_len = struct.unpack_from("<BBH", frame, 2)
    if msg_class != expected_class or msg_id != expected_id:
        return None
    if len(frame) < 6 + payload_len + 2:
        return None
    body = frame[2 : 6 + payload_len]
    ck_a, ck_b = ubx_checksum(body)
    if frame[6 + payload_len] != ck_a or frame[7 + payload_len] != ck_b:
        return None
    return frame[6 : 6 + payload_len]


def parse_ubx_nav_sat(frame: bytes) -> Optional[Dict[str, Any]]:
    """Verify and decode a complete UBX ``NAV-SAT`` (0x01 0x35) frame for satellite C/N0."""
    payload = _verify_ubx_frame(frame, UBX_CLASS_NAV, UBX_ID_NAV_SAT)
    if payload is None or len(payload) < 8:
        return None
    # NAV-SAT layout:
    # 0..3: iTOW (U4), 4: version (U1), 5: numSvs (U1), 6..7: reserved1
    # Repeated 12-byte blocks per SV starting at offset 8:
    #   +0: gnssId (U1), +1: svId (U1), +2: cno (U1, dB-Hz), ...
    num_svs = payload[5]
    if len(payload) != 8 + 12 * num_svs:
        return None
    cn0_values: List[int] = []
    for idx in range(num_svs):
        cno = payload[8 + 12 * idx + 2]
        if cno > 0:
            cn0_values.append(int(cno))
    return {
        "protocol": "UBX_NAV_SAT",
        "num_svs": num_svs,
        "cn0_values": cn0_values,
    }


def parse_ubx_nav_svinfo(frame: bytes) -> Optional[Dict[str, Any]]:
    """Verify and decode a complete UBX ``NAV-SVINFO`` (0x01 0x30) frame for satellite C/N0."""
    payload = _verify_ubx_frame(frame, UBX_CLASS_NAV, UBX_ID_NAV_SVINFO)
    if payload is None or len(payload) < 8:
        return None
    # NAV-SVINFO layout:
    # 0..3: iTOW (U4), 4: numCh (U1), 5: globalFlags (X1), 6..7: reserved2
    # Repeated 12-byte blocks per channel starting at offset 8:
    #   +0: chn (U1), +1: svid (U1), +2: flags (X1), +3: quality (X1), +4: cno (U1, dB-Hz), ...
    num_ch = payload[4]
    if len(payload) != 8 + 12 * num_ch:
        return None
    cn0_values: List[int] = []
    for idx in range(num_ch):
        cno = payload[8 + 12 * idx + 4]
        if cno > 0:
            cn0_values.append(int(cno))
    return {
        "protocol": "UBX_NAV_SVINFO",
        "num_ch": num_ch,
        "cn0_values": cn0_values,
    }


def extract_ubx_nav_pvt_frames(buf: bytearray) -> List[Dict[str, Any]]:
    """Scan and consume any complete UBX ``NAV-PVT`` frames from ``buf``."""
    decoded: List[Dict[str, Any]] = []
    idx = 0
    while idx + 6 <= len(buf):
        if buf[idx] == UBX_SYNC_1 and buf[idx + 1] == UBX_SYNC_2:
            msg_class, msg_id, payload_len = struct.unpack_from("<BBH", buf, idx + 2)
            frame_len = 6 + payload_len + 2
            if payload_len > UBX_MAX_PAYLOAD_LEN:
                idx += 2
                continue
            if idx + frame_len > len(buf):
                # Wait for remaining bytes of this frame
                break
            frame = bytes(buf[idx : idx + frame_len])
            if msg_class == UBX_CLASS_NAV and msg_id == UBX_ID_NAV_PVT:
                parsed = parse_ubx_nav_pvt(frame)
                if parsed is not None:
                    decoded.append(parsed)
                    del buf[idx : idx + frame_len]
                    continue
            # Valid or unknown UBX frame — advance past sync
            idx += 2
        else:
            idx += 1
    return decoded


def demux_gnss_stream(buf: bytearray) -> List[Tuple[str, Any]]:
    """Single-pass stream demultiplexer for interleaved UBX binary frames and ASCII NMEA lines.

    Scans ``buf`` from index 0, pausing when an incomplete UBX frame (with valid
    length bound) or incomplete NMEA sentence is encountered so partial binary
    frames containing ``0x0A`` bytes are never sliced apart.

    Returns ordered ``(kind, payload)`` tuples where ``kind`` is one of:
    - ``"ubx_nav_pvt"``: decoded ``parse_ubx_nav_pvt`` dict
    - ``"ubx_nav_sat"``: decoded ``parse_ubx_nav_sat`` dict
    - ``"ubx_nav_svinfo"``: decoded ``parse_ubx_nav_svinfo`` dict
    - ``"nmea_line"``: ASCII NMEA sentence string starting with ``$``
    """
    events: List[Tuple[str, Any]] = []
    ubx_sync = bytes([UBX_SYNC_1, UBX_SYNC_2])

    while buf:
        first = buf[0]

        # 1. Potential UBX binary frame starting at index 0
        if first == UBX_SYNC_1:
            if len(buf) < 2:
                # Could be a split 0xB5 0x62 sync header; wait for next read
                break
            if buf[1] != UBX_SYNC_2:
                # Stray 0xB5 noise byte
                del buf[:1]
                continue
            if len(buf) < 6:
                # Incomplete UBX header; wait for next read
                break
            msg_class, msg_id, payload_len = struct.unpack_from("<BBH", buf, 2)
            if payload_len > UBX_MAX_PAYLOAD_LEN:
                # Exceeds valid length bound — false sync; advance past 0xB5 0x62
                del buf[:2]
                continue
            frame_len = 6 + payload_len + 2
            if len(buf) < frame_len:
                # Valid length bound, incomplete frame — pause and wait for next read
                break
            frame = bytes(buf[:frame_len])
            ck_a, ck_b = ubx_checksum(frame[2 : 6 + payload_len])
            if frame[6 + payload_len] != ck_a or frame[7 + payload_len] != ck_b:
                # Fletcher-8 mismatch — false sync; advance past 0xB5 0x62
                del buf[:2]
                continue
            # Valid complete UBX frame — consume in full
            del buf[:frame_len]
            if msg_class == UBX_CLASS_NAV:
                if msg_id == UBX_ID_NAV_PVT:
                    parsed = parse_ubx_nav_pvt(frame)
                    if parsed is not None:
                        events.append(("ubx_nav_pvt", parsed))
                elif msg_id == UBX_ID_NAV_SAT:
                    parsed = parse_ubx_nav_sat(frame)
                    if parsed is not None:
                        events.append(("ubx_nav_sat", parsed))
                elif msg_id == UBX_ID_NAV_SVINFO:
                    parsed = parse_ubx_nav_svinfo(frame)
                    if parsed is not None:
                        events.append(("ubx_nav_svinfo", parsed))
            continue

        # 2. Potential ASCII NMEA sentence starting with '$' at index 0
        if first == 0x24:  # ord("$")
            nl = buf.find(b"\n")
            ubx_pos = buf.find(ubx_sync, 1)
            next_dollar = buf.find(b"$", 1)

            # Determine earliest interrupting marker before '\n'
            earliest_interrupt = -1
            for pos in (ubx_pos, next_dollar):
                if pos != -1 and (nl == -1 or pos < nl):
                    if earliest_interrupt == -1 or pos < earliest_interrupt:
                        earliest_interrupt = pos

            if earliest_interrupt != -1:
                # Truncated/corrupt NMEA prefix before next UBX frame or '$'
                del buf[:earliest_interrupt]
                continue

            if nl == -1:
                if len(buf) > NMEA_MAX_LINE_LEN:
                    # Runaway non-NMEA data after stray '$'
                    del buf[:1]
                    continue
                # Incomplete NMEA sentence; wait for '\n' in next read
                break

            line_bytes = bytes(buf[: nl + 1])
            del buf[: nl + 1]
            line_str = line_bytes.decode("ascii", errors="ignore")
            events.append(("nmea_line", line_str))
            continue

        # 3. Unrecognized leading noise byte(s) — skip to next 0xB5 or '$'
        next_ubx = buf.find(bytes([UBX_SYNC_1]), 1)
        next_dollar = buf.find(b"$", 1)
        candidates = [p for p in (next_ubx, next_dollar) if p != -1]
        if candidates:
            del buf[: min(candidates)]
        else:
            buf.clear()
            break

    return events


# ---------------------------------------------------------------------------
# Fix aggregator (combines GGA + GSV + RMC or UBX NAV-PVT, ZERO-MOCK)
# ---------------------------------------------------------------------------


@dataclass
class GnssFixAggregator:
    """Combines NMEA GGA/GSV/RMC and UBX NAV-PVT into verified fix records."""

    device: Optional[str] = None
    _gsv_partial: Dict[str, List[int]] = field(default_factory=dict)
    _gsv_cn0_by_talker: Dict[str, List[int]] = field(default_factory=dict)
    _last_rmc_date: Optional[str] = None
    _last_rmc_valid: Optional[bool] = None
    _last_rmc_utc_time: Optional[str] = None
    _last_cn0_mean: Optional[float] = None
    _last_cn0_sv_count: int = 0
    valid_sentences: int = 0
    invalid_sentences: int = 0

    def _recompute_cn0(self) -> None:
        all_vals: List[int] = []
        for vals in self._gsv_cn0_by_talker.values():
            all_vals.extend(vals)
        if all_vals:
            self._last_cn0_mean = round(sum(all_vals) / len(all_vals), 2)
            self._last_cn0_sv_count = len(all_vals)
        else:
            self._last_cn0_mean = None
            self._last_cn0_sv_count = 0

    @property
    def cn0_mean(self) -> Optional[float]:
        return self._last_cn0_mean

    @property
    def cn0_sv_count(self) -> int:
        return self._last_cn0_sv_count

    def feed_nmea_line(self, line: str, now_ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Process one NMEA-0183 line. Returns a state/fix record on GGA or RMC updates."""
        stripped = line.strip()
        if not stripped:
            return None
        ok, body = verify_nmea_checksum(stripped)
        if not ok or body is None:
            self.invalid_sentences += 1
            return None

        self.valid_sentences += 1
        sid = body.split(",", 1)[0]

        if sid.endswith("GSV"):
            parsed = parse_gsv(stripped)
            if parsed is None:
                return None
            talker = parsed["talker"]
            if parsed["msg_num"] == 1:
                self._gsv_partial[talker] = []
            bucket = self._gsv_partial.setdefault(talker, [])
            for sv in parsed["satellites"]:
                c = sv.get("cn0")
                if c is not None and c > 0:
                    bucket.append(int(c))
            if parsed["msg_num"] >= parsed["total_msgs"]:
                self._gsv_cn0_by_talker[talker] = list(bucket)
                self._recompute_cn0()
            return None

        if sid.endswith("RMC"):
            parsed = parse_rmc(stripped)
            if parsed is None:
                return None
            self._last_rmc_valid = bool(parsed["fix_valid"])
            if parsed["utc_date"]:
                self._last_rmc_date = parsed["utc_date"]
            if parsed["utc_time"]:
                self._last_rmc_utc_time = parsed["utc_time"]
            return None

        if sid.endswith("GGA"):
            parsed = parse_gga(stripped)
            if parsed is None:
                return None
            ts = time.time() if now_ts is None else now_ts
            utc_time: Optional[str] = None
            if self._last_rmc_date and parsed["utc_hms"]:
                utc_time = f"{self._last_rmc_date}T{parsed['utc_hms']}Z"
            elif self._last_rmc_utc_time:
                utc_time = self._last_rmc_utc_time

            fix_valid = bool(parsed["fix_valid"])
            if self._last_rmc_valid is False:
                # RMC explicitly reports void ('V') — do not emit a live fix
                fix_valid = False

            if fix_valid:
                return {
                    "ts": round(ts, 3),
                    "utc_time": utc_time,
                    "source": "usb_nmea",
                    "device": self.device,
                    "state": STATE_LIVE_USB_NMEA,
                    "fix_valid": True,
                    "fix_quality": parsed["fix_quality"],
                    "lat": parsed["lat"],
                    "lon": parsed["lon"],
                    "alt": parsed["alt"],
                    "sats": parsed["sats"],
                    "cn0": self._last_cn0_mean,
                    "cn0_sv_count": self._last_cn0_sv_count,
                    "hdop": parsed["hdop"],
                }

            return {
                "ts": round(ts, 3),
                "utc_time": utc_time,
                "source": "usb_nmea",
                "device": self.device,
                "state": STATE_STANDBY_NO_FIX,
                "fix_valid": False,
                "fix_quality": parsed["fix_quality"],
                "lat": None,
                "lon": None,
                "alt": None,
                "sats": parsed["sats"] if parsed["sats"] is not None else 0,
                "cn0": self._last_cn0_mean,
                "cn0_sv_count": self._last_cn0_sv_count,
                "hdop": parsed["hdop"],
            }

        return None

    def feed_ubx_cn0(self, cn0_values: Sequence[int]) -> None:
        """Update C/N0 telemetry from decoded UBX ``NAV-SAT`` or ``NAV-SVINFO`` values."""
        valid = [int(c) for c in cn0_values if c is not None and int(c) > 0]
        if valid:
            self._last_cn0_mean = round(sum(valid) / len(valid), 2)
            self._last_cn0_sv_count = len(valid)
        else:
            self._last_cn0_mean = None
            self._last_cn0_sv_count = 0

    def feed_ubx_nav_sat(self, sat_msg: Dict[str, Any]) -> None:
        """Update C/N0 telemetry from a decoded UBX ``NAV-SAT`` dict."""
        self.feed_ubx_cn0(sat_msg.get("cn0_values") or ())

    def feed_ubx_nav_svinfo(self, svinfo_msg: Dict[str, Any]) -> None:
        """Update C/N0 telemetry from a decoded UBX ``NAV-SVINFO`` dict."""
        self.feed_ubx_cn0(svinfo_msg.get("cn0_values") or ())

    def feed_ubx_nav_pvt(
        self, pvt: Dict[str, Any], now_ts: Optional[float] = None
    ) -> Dict[str, Any]:
        """Convert a decoded UBX NAV-PVT dict into a standardized fix/state record."""
        ts = time.time() if now_ts is None else now_ts
        fix_valid = bool(pvt.get("fix_valid"))
        if fix_valid:
            return {
                "ts": round(ts, 3),
                "utc_time": pvt.get("utc_time"),
                "source": "usb_ubx",
                "device": self.device,
                "state": STATE_LIVE_USB_UBX,
                "fix_valid": True,
                "fix_quality": pvt.get("fix_type"),
                "lat": pvt.get("lat"),
                "lon": pvt.get("lon"),
                "alt": pvt.get("alt"),
                "sats": pvt.get("sats"),
                "cn0": self._last_cn0_mean,
                "cn0_sv_count": self._last_cn0_sv_count,
                "hdop": None,
            }
        return {
            "ts": round(ts, 3),
            "utc_time": pvt.get("utc_time"),
            "source": "usb_ubx",
            "device": self.device,
            "state": STATE_STANDBY_NO_FIX,
            "fix_valid": False,
            "fix_quality": pvt.get("fix_type", 0),
            "lat": None,
            "lon": None,
            "alt": None,
            "sats": pvt.get("sats", 0),
            "cn0": self._last_cn0_mean,
            "cn0_sv_count": self._last_cn0_sv_count,
            "hdop": None,
        }


# ---------------------------------------------------------------------------
# POSIX termios serial port reader
# ---------------------------------------------------------------------------


class SerialDisconnectError(OSError):
    """Raised when the USB serial device disconnects or yields EOF."""


class PosixSerialReader:
    """Stdlib POSIX ``termios`` + ``select`` raw 8N1 serial reader."""

    def __init__(self, device: str, baud: int = 9600) -> None:
        self.device = device
        self.baud = baud
        self.fd: Optional[int] = None

    def open(self) -> None:
        if self.fd is not None:
            return
        flags = os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK
        fd = os.open(self.device, flags)
        try:
            self._configure_termios(fd, self.baud)
        except Exception:
            os.close(fd)
            raise
        self.fd = fd

    @staticmethod
    def _configure_termios(fd: int, baud: int) -> None:
        if not os.isatty(fd):
            return
        baud_const = BAUD_MAP.get(baud, termios.B9600)
        attrs = termios.tcgetattr(fd)
        # Raw 8N1, no flow control, no echo, local receiver enabled
        attrs[0] &= ~(
            termios.IGNBRK
            | termios.BRKINT
            | termios.PARMRK
            | termios.ISTRIP
            | termios.INLCR
            | termios.IGNCR
            | termios.ICRNL
            | termios.IXON
        )
        attrs[1] &= ~termios.OPOST
        attrs[2] &= ~(termios.CSIZE | termios.PARENB)
        attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] &= ~(
            termios.ECHO
            | termios.ECHONL
            | termios.ICANON
            | termios.ISIG
            | termios.IEXTEN
        )
        attrs[4] = baud_const
        attrs[5] = baud_const
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

    def read_chunk(self, timeout: float = 0.5, max_bytes: int = 4096) -> bytes:
        if self.fd is None:
            raise SerialDisconnectError(errno.EBADF, "serial port is closed")
        try:
            readable, _, errored = select.select([self.fd], [], [self.fd], timeout)
        except (OSError, ValueError) as exc:
            raise SerialDisconnectError(errno.EIO, f"select failed: {exc}") from exc

        if errored:
            raise SerialDisconnectError(errno.EIO, "serial fd reported error condition")
        if not readable:
            return b""

        try:
            chunk = os.read(self.fd, max_bytes)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return b""
            raise SerialDisconnectError(exc.errno or errno.EIO, str(exc)) from exc

        if chunk == b"":
            raise SerialDisconnectError(errno.ENODEV, "EOF on serial device (unplugged)")
        return chunk

    def close(self) -> None:
        if self.fd is not None:
            fd = self.fd
            self.fd = None
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Self-healing capture loop
# ---------------------------------------------------------------------------


def build_status_snapshot(
    state: str,
    reason: str,
    device: Optional[str] = None,
    record: Optional[Dict[str, Any]] = None,
    fix_count: int = 0,
    modem_audit_summary: Optional[Dict[str, Any]] = None,
    rss_mb: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a ZERO-MOCK compliant atomic status snapshot for ``out/status.json``."""
    is_live = state in (STATE_LIVE_USB_NMEA, STATE_LIVE_USB_UBX) and record is not None
    return {
        "ts": round(time.time(), 3),
        "utc_time": record.get("utc_time") if (is_live and record) else utc_iso(),
        "state": state,
        "reason": reason,
        "device": device,
        "lat": record.get("lat") if (is_live and record) else None,
        "lon": record.get("lon") if (is_live and record) else None,
        "alt": record.get("alt") if (is_live and record) else None,
        "sats": record.get("sats") if record else None,
        "cn0": record.get("cn0") if record else None,
        "cn0_sv_count": record.get("cn0_sv_count") if record else None,
        "fix_count": fix_count,
        "synthetic_rows": 0,
        "rss_mb": rss_mb,
        "modem_audit_summary": modem_audit_summary,
    }


class SelfHealingGnssCapture:
    """Continuous USB serial GNSS capture with disconnect detection and capped backoff."""

    def __init__(
        self,
        out_dir: Path = DEFAULT_OUT_DIR,
        baud: int = 9600,
        device_finder: Optional[Callable[[], Tuple[Optional[str], str]]] = None,
        reader_factory: Optional[Callable[[str, int], Any]] = None,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        read_timeout_s: float = 0.5,
        modem_audit_summary: Optional[Dict[str, Any]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.status_path = self.out_dir / DEFAULT_STATUS_PATH.name
        self.jsonl_path = self.out_dir / DEFAULT_JSONL_PATH.name
        self.events_path = self.out_dir / DEFAULT_EVENTS_PATH.name
        self.baud = baud
        self.device_finder = device_finder
        self.reader_factory = reader_factory or (lambda dev, b: PosixSerialReader(dev, b))
        self.initial_backoff_s = initial_backoff_s
        self.max_backoff_s = max_backoff_s
        self.read_timeout_s = read_timeout_s
        self.modem_audit_summary = modem_audit_summary
        self.sleep_fn = sleep_fn

        self._stop_event = threading.Event()
        self._active_reader: Optional[Any] = None
        self.fix_count = 0
        self.last_state: str = STATE_STANDBY_NO_USB_SERIAL
        self.backoff_history: List[float] = []

    def request_stop(self, _signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()
        if self._active_reader is not None:
            try:
                self._active_reader.close()
            except OSError:
                pass

    def _log_event(self, event: str, state: str, **extra: Any) -> None:
        rec: Dict[str, Any] = {
            "ts": round(time.time(), 3),
            "utc_time": utc_iso(),
            "event": event,
            "state": state,
        }
        rec.update(extra)
        append_jsonl(self.events_path, rec)

    def _emit_status(
        self,
        state: str,
        reason: str,
        device: Optional[str] = None,
        record: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rss_mb, _ = measure_pipeline_rss_mb()
        snap = build_status_snapshot(
            state=state,
            reason=reason,
            device=device,
            record=record,
            fix_count=self.fix_count,
            modem_audit_summary=self.modem_audit_summary,
            rss_mb=rss_mb,
        )
        write_json_atomic(self.status_path, snap)
        if state != self.last_state:
            self._log_event(
                "state_transition",
                state=state,
                prev_state=self.last_state,
                device=device,
                reason=reason,
            )
            self.last_state = state
        return snap

    def _emit_safe_standby(
        self,
        state: str,
        reason: str,
        device: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Emit a ZERO-MOCK standby snapshot without allowing JSON ValueError to escape."""
        try:
            return self._emit_status(
                state=state,
                reason=reason,
                device=device,
                record=None,
            )
        except ValueError:
            snap = build_status_snapshot(
                state=state,
                reason=reason,
                device=device,
                record=None,
                fix_count=self.fix_count,
                modem_audit_summary=None,
                rss_mb=None,
            )
            try:
                write_json_atomic(self.status_path, snap)
            except ValueError:
                pass
            if state != self.last_state:
                try:
                    self._log_event(
                        "state_transition",
                        state=state,
                        prev_state=self.last_state,
                        device=device,
                        reason=reason,
                    )
                except ValueError:
                    pass
                self.last_state = state
            return snap

    def _sleep_interruptible(
        self,
        seconds: float,
        deadline: Optional[float] = None,
    ) -> None:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            seconds = min(seconds, remaining)
        if seconds <= 0:
            return
        self.backoff_history.append(seconds)
        if self.sleep_fn is time.sleep:
            self._stop_event.wait(timeout=seconds)
        else:
            self.sleep_fn(seconds)

    def _process_buffer(
        self,
        raw_buf: bytearray,
        aggregator: GnssFixAggregator,
        device: str,
    ) -> List[Dict[str, Any]]:
        emitted: List[Dict[str, Any]] = []
        # Single-pass stream demultiplexer for UBX binary frames and ASCII NMEA lines
        for kind, payload in demux_gnss_stream(raw_buf):
            if kind == "ubx_nav_sat":
                aggregator.feed_ubx_nav_sat(payload)
            elif kind == "ubx_nav_svinfo":
                aggregator.feed_ubx_nav_svinfo(payload)
            elif kind == "ubx_nav_pvt":
                rec = aggregator.feed_ubx_nav_pvt(payload)
                emitted.append(rec)
            elif kind == "nmea_line":
                rec = aggregator.feed_nmea_line(payload)
                if rec is not None:
                    emitted.append(rec)

        # Guard against unbounded buffer growth on garbage serial streams
        if len(raw_buf) > 16384:
            del raw_buf[:-1024]

        accepted: List[Dict[str, Any]] = []
        for rec in emitted:
            if rec.get("fix_valid"):
                try:
                    append_jsonl(self.jsonl_path, rec)
                except ValueError as exc:
                    try:
                        self._log_event(
                            "serialization_error",
                            state=STATE_STANDBY_NO_FIX,
                            device=device,
                            error=str(exc),
                        )
                    except ValueError:
                        pass
                    self._emit_safe_standby(
                        state=STATE_STANDBY_NO_FIX,
                        reason=f"json_serialization_error: {exc}",
                        device=device,
                    )
                    continue
                self.fix_count += 1
                try:
                    self._emit_status(
                        state=rec["state"],
                        reason="verified_fix",
                        device=device,
                        record=rec,
                    )
                except ValueError as exc:
                    try:
                        self._log_event(
                            "serialization_error",
                            state=STATE_STANDBY_NO_FIX,
                            device=device,
                            error=str(exc),
                        )
                    except ValueError:
                        pass
                    self._emit_safe_standby(
                        state=STATE_STANDBY_NO_FIX,
                        reason=f"json_serialization_error: {exc}",
                        device=device,
                    )
                    continue
                accepted.append(rec)
            else:
                try:
                    self._emit_status(
                        state=STATE_STANDBY_NO_FIX,
                        reason="receiver_connected_no_fix",
                        device=device,
                        record=rec,
                    )
                except ValueError as exc:
                    try:
                        self._log_event(
                            "serialization_error",
                            state=STATE_STANDBY_NO_FIX,
                            device=device,
                            error=str(exc),
                        )
                    except ValueError:
                        pass
                    self._emit_safe_standby(
                        state=STATE_STANDBY_NO_FIX,
                        reason=f"json_serialization_error: {exc}",
                        device=device,
                    )
                    continue
                accepted.append(rec)
        return accepted

    def run(
        self,
        duration_seconds: Optional[float] = None,
        max_cycles: Optional[int] = None,
        install_signals: bool = False,
    ) -> Dict[str, Any]:
        """Run the self-healing capture loop until duration/cycles expire or stop is requested."""
        prev_sigterm = None
        prev_sigint = None
        if install_signals:
            prev_sigterm = signal.signal(signal.SIGTERM, self.request_stop)
            prev_sigint = signal.signal(signal.SIGINT, self.request_stop)

        deadline = (
            time.monotonic() + duration_seconds
            if duration_seconds is not None and duration_seconds > 0
            else None
        )
        if duration_seconds == 0:
            max_cycles = 1 if max_cycles is None else min(max_cycles, 1)
        backoff = self.initial_backoff_s
        cycles = 0
        last_snap: Dict[str, Any] = {}

        try:
            while not self._stop_event.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                cycles += 1

                if self.device_finder is None:
                    dev_path, finder_state = None, STATE_STANDBY_NO_USB_SERIAL
                else:
                    dev_path, finder_state = self.device_finder()

                if not dev_path:
                    reason = (
                        "usb_serial_permission_denied"
                        if finder_state == STATE_STANDBY_USB_PERM_DENIED
                        else "no_usb_serial_device_detected"
                    )
                    last_snap = self._emit_status(
                        state=finder_state,
                        reason=reason,
                        device=None,
                        record=None,
                    )
                    if duration_seconds == 0 or (max_cycles is not None and cycles >= max_cycles):
                        break
                    self._sleep_interruptible(backoff, deadline=deadline)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue

                reader = self.reader_factory(dev_path, self.baud)
                self._active_reader = reader
                aggregator = GnssFixAggregator(device=dev_path)
                raw_buf = bytearray()

                try:
                    reader.open()
                except PermissionError:
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_USB_PERM_DENIED,
                        reason=f"permission_denied_opening_{dev_path}",
                        device=dev_path,
                    )
                    reader.close()
                    self._active_reader = None
                    if max_cycles is not None and cycles >= max_cycles:
                        break
                    self._sleep_interruptible(backoff, deadline=deadline)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue
                except OSError as exc:
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_NO_USB_SERIAL,
                        reason=f"open_failed: {exc}",
                        device=dev_path,
                    )
                    reader.close()
                    self._active_reader = None
                    if max_cycles is not None and cycles >= max_cycles:
                        break
                    self._sleep_interruptible(backoff, deadline=deadline)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue

                # Successfully opened receiver — report initial STANDBY_NO_FIX
                self._log_event("device_connected", state=STATE_STANDBY_NO_FIX, device=dev_path)
                last_snap = self._emit_status(
                    state=STATE_STANDBY_NO_FIX,
                    reason="serial_opened_awaiting_fix",
                    device=dev_path,
                )

                try:
                    while not self._stop_event.is_set():
                        read_timeout = self.read_timeout_s
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            read_timeout = min(read_timeout, remaining)
                        chunk = reader.read_chunk(timeout=read_timeout)
                        if chunk:
                            raw_buf.extend(chunk)
                            emitted = self._process_buffer(raw_buf, aggregator, dev_path)
                            if emitted:
                                backoff = self.initial_backoff_s
                                last_snap = build_status_snapshot(
                                    state=self.last_state,
                                    reason="capture_active",
                                    device=dev_path,
                                    record=emitted[-1],
                                    fix_count=self.fix_count,
                                    modem_audit_summary=self.modem_audit_summary,
                                )
                        if duration_seconds == 0:
                            break
                except (SerialDisconnectError, OSError) as exc:
                    self._log_event(
                        "device_disconnected",
                        state=STATE_STANDBY_NO_USB_SERIAL,
                        device=dev_path,
                        error=str(exc),
                    )
                    reader.close()
                    self._active_reader = None
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_NO_USB_SERIAL,
                        reason=f"usb_disconnected: {exc}",
                        device=None,
                    )
                    if not self._stop_event.is_set() and (
                        max_cycles is None or cycles < max_cycles
                    ):
                        self._sleep_interruptible(backoff, deadline=deadline)
                        backoff = min(self.max_backoff_s, backoff * 2.0)
                except ValueError as exc:
                    try:
                        self._log_event(
                            "serialization_error",
                            state=STATE_STANDBY_NO_FIX,
                            device=dev_path,
                            error=str(exc),
                        )
                    except ValueError:
                        pass
                    reader.close()
                    self._active_reader = None
                    last_snap = self._emit_safe_standby(
                        state=STATE_STANDBY_NO_FIX,
                        reason=f"json_serialization_error: {exc}",
                        device=dev_path,
                    )
                    if not self._stop_event.is_set() and (
                        max_cycles is None or cycles < max_cycles
                    ):
                        self._sleep_interruptible(backoff, deadline=deadline)
                        backoff = min(self.max_backoff_s, backoff * 2.0)
                finally:
                    reader.close()
                    self._active_reader = None
        finally:
            if self._active_reader is not None:
                try:
                    self._active_reader.close()
                except OSError:
                    pass
                self._active_reader = None
            if install_signals:
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)

        return last_snap
