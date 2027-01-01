#!/usr/bin/env python3
"""Read-only Qualcomm DIAG GNSS frame decoder (0x1476, 0x1477, 0x1478) via lte_phy_tap fanout.

Consumes the read-only loopback DIAG fanout stream published by ``lte_watch.py``
(default ``127.0.0.1:10000``) without ever opening ``/dev/diag`` or writing to
the fanout socket.

Decodes:
- ``0x1476`` (``GNSS_POSITION_REPORT``): WGS-84 position, altitude, HDOP, SV count,
  and GPS time -> ``GnssFixAggregator`` record format (``state="LIVE_MODEM_DIAG"``).
- ``0x1477`` (``GNSS_MEASUREMENT_REPORT``): per-SV C/N0 (dB-Hz), Doppler (Hz),
  and pseudorange (m) -> feeds ``GnssFixAggregator`` C/N0 telemetry.
- ``0x1478`` (``GNSS_CLOCK_SV_REPORT``): receiver clock bias/drift/uncertainty.

Guardrails:
- ZERO-MOCK: never fabricates coordinates or C/N0; emits ``STANDBY_DIAG_BUSY``
  with ``null`` coordinates whenever no active fanout stream is available, and
  ``STANDBY_NO_FIX`` when ``0x1476`` reports an invalid/absent fix.
- OFFLINE-FIRST: Python 3 standard library only; strictly loopback hosts.
- STRICTLY READ-ONLY: never opens ``/dev/diag`` and never writes to the tap socket.
- SELF-HEALING: capped exponential backoff reconnect and clean FD/lock teardown.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gnss_probe import (
    DEFAULT_DIAG_GNSS_JSONL_PATH,
    DEFAULT_EVENTS_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_STATUS_PATH,
    ENV_OPT_IN,
    STATE_LIVE_MODEM_DIAG,
    STATE_STANDBY_DIAG_BUSY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_FIX,
    STATE_STANDBY_OPT_IN_DISABLED,
)
from deck.lab.gnss_probe.io_utils import (
    acquire_exclusive_lock,
    append_jsonl,
    is_opt_in_enabled,
    measure_pipeline_rss_mb,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)
from deck.lab.gnss_probe.nmea_capture import (
    GnssFixAggregator,
    build_status_snapshot,
)

# Qualcomm DIAG GNSS log codes (under DIAG_SUBSYS_GNSS_SOC = 92)
LOG_GNSS_POSITION_REPORT = 0x1476
LOG_GNSS_SV_MEASUREMENT = 0x1477
LOG_GNSS_CLOCK_REPORT = 0x1478

DIAG_GNSS_TARGET_LOG_CODES = frozenset(
    {
        LOG_GNSS_POSITION_REPORT,
        LOG_GNSS_SV_MEASUREMENT,
        LOG_GNSS_CLOCK_REPORT,
    }
)

SUPPORTED_DIAG_GNSS_VERSIONS = frozenset({1, 2})

# 0x1476 position report validity flags
POS_FLAG_VALID = 0x0001
POS_FLAG_ALT_VALID = 0x0002
POS_FLAG_TIME_VALID = 0x0004
POS_FLAG_VEL_VALID = 0x0008

# 0x1478 clock report validity flags
CLOCK_FLAG_TIME_VALID = 0x01
CLOCK_FLAG_FREQ_VALID = 0x02

# GPS epoch (1980-01-06T00:00:00Z) and leap seconds
GPS_EPOCH_UNIX = 315964800
GPS_UTC_LEAP_SECONDS = 18
SECONDS_PER_WEEK = 604800
MS_PER_WEEK = SECONDS_PER_WEEK * 1000

CONSTELLATION_NAMES: Dict[int, str] = {
    0: "GPS",
    1: "GLONASS",
    2: "GALILEO",
    3: "BDS",
    4: "QZSS",
    5: "SBAS",
}

DEFAULT_TAP_HOST = "127.0.0.1"
DEFAULT_TAP_PORT = 10000
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Binary packet layouts (MSM8953 Gen8C DIAG GNSS structs; unverified on-device until live capture)
# 0x1476: version(B), pos_source(B), fix_flags(H), gps_week(H), gps_ms(I),
#         lat_deg(d), lon_deg(d), alt_msl_m(f), hdop(f), sats_used(B), sats_in_view(B)
_POS_0X1476_STRUCT = struct.Struct("<BBHHIddffBB")
POS_0X1476_MIN_LEN = _POS_0X1476_STRUCT.size  # 36 bytes

# 0x1477 header: version(B), sv_count(B), gps_week(H), gps_ms(I)
_MEAS_0X1477_HDR_STRUCT = struct.Struct("<BBHI")
MEAS_0X1477_HDR_LEN = _MEAS_0X1477_HDR_STRUCT.size  # 8 bytes

# 0x1477 per-SV entry: constellation(B), sv_id(B), cn0_dbhz_x10(H), doppler_hz(f), pseudorange_m(d)
_MEAS_0X1477_SV_STRUCT = struct.Struct("<BBHfd")
MEAS_0X1477_SV_LEN = _MEAS_0X1477_SV_STRUCT.size  # 16 bytes

# 0x1478: version(B), clock_flags(B), gps_week(H), gps_ms(I),
#         clock_bias_ns(d), clock_drift_ns_s(f), clock_unc_ns(f)
_CLK_0X1478_STRUCT = struct.Struct("<BBHIdff")
CLK_0X1478_MIN_LEN = _CLK_0X1478_STRUCT.size  # 24 bytes


def gps_time_to_utc_iso(gps_week: int, gps_ms: int) -> Optional[str]:
    """Convert GPS week + milliseconds-of-week to an ISO-8601 UTC timestamp string."""
    if gps_week < 0 or not (0 <= gps_ms < MS_PER_WEEK):
        return None
    unix_ts = GPS_EPOCH_UNIX + (gps_week * SECONDS_PER_WEEK) + (gps_ms / 1000.0) - GPS_UTC_LEAP_SECONDS
    try:
        dt = datetime.datetime.fromtimestamp(unix_ts, tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def unix_ts_to_utc_iso(unix_ts: Optional[float]) -> Optional[str]:
    """Convert a finite UNIX epoch timestamp to ISO-8601 UTC string, or None."""
    if unix_ts is None or not math.isfinite(unix_ts):
        return None
    try:
        dt = datetime.datetime.fromtimestamp(unix_ts, tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Binary builders (used for unit tests and protocol documentation)
# ---------------------------------------------------------------------------


def build_0x1476_payload(
    *,
    version: int = 1,
    pos_source: int = 3,
    fix_flags: int = POS_FLAG_VALID | POS_FLAG_ALT_VALID | POS_FLAG_TIME_VALID,
    gps_week: int = 2400,
    gps_ms: int = 345600000,
    lat_deg: float = 37.7749,
    lon_deg: float = -122.4194,
    alt_msl_m: float = 18.5,
    hdop: float = 1.1,
    sats_used: int = 8,
    sats_in_view: int = 12,
) -> bytes:
    """Build a binary Qualcomm DIAG ``0x1476`` GNSS Position Report payload."""
    return _POS_0X1476_STRUCT.pack(
        version & 0xFF,
        pos_source & 0xFF,
        fix_flags & 0xFFFF,
        gps_week & 0xFFFF,
        gps_ms & 0xFFFFFFFF,
        float(lat_deg),
        float(lon_deg),
        float(alt_msl_m),
        float(hdop),
        sats_used & 0xFF,
        sats_in_view & 0xFF,
    )


def build_0x1477_payload(
    sv_entries: Sequence[Tuple[int, int, float, float, float]],
    *,
    version: int = 1,
    gps_week: int = 2400,
    gps_ms: int = 345600000,
) -> bytes:
    """Build a binary Qualcomm DIAG ``0x1477`` GNSS SV Measurement payload.

    Each entry in ``sv_entries`` is ``(constellation, sv_id, cn0_dbhz, doppler_hz, pseudorange_m)``.
    """
    out = bytearray(
        _MEAS_0X1477_HDR_STRUCT.pack(
            version & 0xFF,
            len(sv_entries) & 0xFF,
            gps_week & 0xFFFF,
            gps_ms & 0xFFFFFFFF,
        )
    )
    for constellation, sv_id, cn0_dbhz, doppler_hz, pseudorange_m in sv_entries:
        cn0_x10 = max(0, min(65535, int(round(float(cn0_dbhz) * 10.0))))
        out.extend(
            _MEAS_0X1477_SV_STRUCT.pack(
                constellation & 0xFF,
                sv_id & 0xFF,
                cn0_x10,
                float(doppler_hz),
                float(pseudorange_m),
            )
        )
    return bytes(out)


def build_0x1478_payload(
    *,
    version: int = 1,
    clock_flags: int = CLOCK_FLAG_TIME_VALID | CLOCK_FLAG_FREQ_VALID,
    gps_week: int = 2400,
    gps_ms: int = 345600000,
    clock_bias_ns: float = 123.45,
    clock_drift_ns_s: float = -0.25,
    clock_unc_ns: float = 12.5,
) -> bytes:
    """Build a binary Qualcomm DIAG ``0x1478`` GNSS Clock Report payload."""
    return _CLK_0X1478_STRUCT.pack(
        version & 0xFF,
        clock_flags & 0xFF,
        gps_week & 0xFFFF,
        gps_ms & 0xFFFFFFFF,
        float(clock_bias_ns),
        float(clock_drift_ns_s),
        float(clock_unc_ns),
    )


# ---------------------------------------------------------------------------
# Binary parsers (strict bounds, finiteness, and ZERO-MOCK validation)
# ---------------------------------------------------------------------------


def parse_diag_gnss_position(
    payload: bytes,
    qc_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse a Qualcomm DIAG ``0x1476`` GNSS Position Report payload.

    Returns ``None`` on truncated payloads, unsupported struct versions, or
    corrupt non-finite/out-of-range coordinates. Valid no-fix frames return a
    dict with ``fix_valid=False`` and ``lat=lon=alt=None`` (ZERO-MOCK).
    """
    if not payload or len(payload) < POS_0X1476_MIN_LEN:
        return None
    (
        version,
        pos_source,
        fix_flags,
        gps_week,
        gps_ms,
        lat_deg,
        lon_deg,
        alt_msl_m,
        hdop_raw,
        sats_used,
        sats_in_view,
    ) = _POS_0X1476_STRUCT.unpack_from(payload, 0)

    if version not in SUPPORTED_DIAG_GNSS_VERSIONS:
        return None

    time_valid = bool(fix_flags & POS_FLAG_TIME_VALID)
    utc_time = gps_time_to_utc_iso(gps_week, gps_ms) if time_valid else unix_ts_to_utc_iso(qc_ts)

    hdop: Optional[float] = None
    if math.isfinite(hdop_raw) and 0.0 < hdop_raw < 100.0:
        hdop = round(float(hdop_raw), 2)

    pos_valid = bool(fix_flags & POS_FLAG_VALID) and pos_source >= 1
    alt_valid = bool(fix_flags & POS_FLAG_ALT_VALID)

    if not pos_valid:
        return {
            "log_code": "0x1476",
            "version": version,
            "pos_source": pos_source,
            "fix_flags": fix_flags,
            "gps_week": gps_week,
            "gps_ms": gps_ms,
            "utc_time": utc_time,
            "fix_valid": False,
            "lat": None,
            "lon": None,
            "alt": None,
            "hdop": hdop,
            "sats": sats_used,
            "sats_in_view": sats_in_view,
            "struct_verified_on_device": False,
        }

    if not (math.isfinite(lat_deg) and math.isfinite(lon_deg)):
        return None
    if not (-90.0 <= lat_deg <= 90.0 and -180.0 <= lon_deg <= 180.0):
        return None

    alt: Optional[float] = None
    if alt_valid and math.isfinite(alt_msl_m) and -1000.0 <= alt_msl_m <= 100000.0:
        alt = round(float(alt_msl_m), 2)

    return {
        "log_code": "0x1476",
        "version": version,
        "pos_source": pos_source,
        "fix_flags": fix_flags,
        "gps_week": gps_week,
        "gps_ms": gps_ms,
        "utc_time": utc_time,
        "fix_valid": True,
        "lat": round(float(lat_deg), 7),
        "lon": round(float(lon_deg), 7),
        "alt": alt,
        "hdop": hdop,
        "sats": sats_used,
        "sats_in_view": sats_in_view,
        "struct_verified_on_device": False,
    }


def parse_diag_gnss_measurement(
    payload: bytes,
    qc_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse a Qualcomm DIAG ``0x1477`` GNSS SV Measurement payload.

    Extracts per-SV C/N0 (dB-Hz), Doppler (Hz), and pseudorange (m), filtering
    positive C/N0 values (``> 0``) for ZERO-MOCK telemetry.
    """
    if not payload or len(payload) < MEAS_0X1477_HDR_LEN:
        return None
    version, sv_count, gps_week, gps_ms = _MEAS_0X1477_HDR_STRUCT.unpack_from(payload, 0)
    if version not in SUPPORTED_DIAG_GNSS_VERSIONS:
        return None
    needed = MEAS_0X1477_HDR_LEN + sv_count * MEAS_0X1477_SV_LEN
    if len(payload) < needed:
        return None

    utc_time = gps_time_to_utc_iso(gps_week, gps_ms) or unix_ts_to_utc_iso(qc_ts)
    cn0_values: List[float] = []
    satellites: List[Dict[str, Any]] = []

    for idx in range(sv_count):
        off = MEAS_0X1477_HDR_LEN + idx * MEAS_0X1477_SV_LEN
        constellation, sv_id, cn0_x10, doppler_hz, pseudorange_m = _MEAS_0X1477_SV_STRUCT.unpack_from(
            payload, off
        )
        cn0_dbhz = round(cn0_x10 / 10.0, 1) if cn0_x10 > 0 else None
        if cn0_dbhz is not None and cn0_dbhz > 0.0:
            cn0_values.append(cn0_dbhz)
        satellites.append(
            {
                "constellation_id": constellation,
                "constellation": CONSTELLATION_NAMES.get(constellation, f"UNKNOWN_{constellation}"),
                "sv_id": sv_id,
                "cn0": cn0_dbhz,
                "doppler_hz": round(float(doppler_hz), 3) if math.isfinite(doppler_hz) else None,
                "pseudorange_m": round(float(pseudorange_m), 3) if math.isfinite(pseudorange_m) else None,
            }
        )

    cn0_mean = round(sum(cn0_values) / len(cn0_values), 2) if cn0_values else None
    return {
        "log_code": "0x1477",
        "version": version,
        "gps_week": gps_week,
        "gps_ms": gps_ms,
        "utc_time": utc_time,
        "sv_count": sv_count,
        "cn0_values": cn0_values,
        "cn0_mean": cn0_mean,
        "cn0_sv_count": len(cn0_values),
        "satellites": satellites,
        "struct_verified_on_device": False,
    }


def parse_diag_gnss_clock(
    payload: bytes,
    qc_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse a Qualcomm DIAG ``0x1478`` GNSS Clock/Time Report payload."""
    if not payload or len(payload) < CLK_0X1478_MIN_LEN:
        return None
    (
        version,
        clock_flags,
        gps_week,
        gps_ms,
        clock_bias_ns,
        clock_drift_ns_s,
        clock_unc_ns,
    ) = _CLK_0X1478_STRUCT.unpack_from(payload, 0)
    if version not in SUPPORTED_DIAG_GNSS_VERSIONS:
        return None

    time_valid = bool(clock_flags & CLOCK_FLAG_TIME_VALID)
    freq_valid = bool(clock_flags & CLOCK_FLAG_FREQ_VALID)
    utc_time = gps_time_to_utc_iso(gps_week, gps_ms) if time_valid else unix_ts_to_utc_iso(qc_ts)

    return {
        "log_code": "0x1478",
        "version": version,
        "clock_flags": clock_flags,
        "time_valid": time_valid,
        "freq_valid": freq_valid,
        "gps_week": gps_week,
        "gps_ms": gps_ms,
        "utc_time": utc_time,
        "clock_bias_ns": round(float(clock_bias_ns), 3) if math.isfinite(clock_bias_ns) else None,
        "clock_drift_ns_s": round(float(clock_drift_ns_s), 4) if math.isfinite(clock_drift_ns_s) else None,
        "clock_unc_ns": round(float(clock_unc_ns), 3) if math.isfinite(clock_unc_ns) else None,
        "struct_verified_on_device": False,
    }


# ---------------------------------------------------------------------------
# Stateful DIAG GNSS decoder & fanout consumer
# ---------------------------------------------------------------------------


def _load_hdlc_helpers():
    """Lazily import HdlcDeframer and unpack_diag_log from lte_phy_tap without circular import."""
    try:
        from deck.lab import lte_phy_tap
    except ImportError:  # pragma: no cover - direct script execution
        _lab_dir = str(Path(__file__).resolve().parent.parent)
        if _lab_dir not in sys.path:
            sys.path.insert(0, _lab_dir)
        import lte_phy_tap  # type: ignore
    return lte_phy_tap.HdlcDeframer, lte_phy_tap.unpack_diag_log, lte_phy_tap.lte_decode.qc_ts


class DiagGnssDecoder:
    """Stateful decoder converting DIAG ``0x1476``–``0x1478`` frames into ``gnss_probe`` artifacts."""

    def __init__(
        self,
        out_dir: Path = DEFAULT_OUT_DIR,
        device: str = f"diag_fanout://{DEFAULT_TAP_HOST}:{DEFAULT_TAP_PORT}",
        jsonl_name: str = DEFAULT_DIAG_GNSS_JSONL_PATH.name,
        modem_audit_summary: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.device = device
        self.status_path = self.out_dir / DEFAULT_STATUS_PATH.name
        self.jsonl_path = self.out_dir / jsonl_name
        self.events_path = self.out_dir / DEFAULT_EVENTS_PATH.name
        self.modem_audit_summary = modem_audit_summary

        self.aggregator = GnssFixAggregator(device=device)
        self._deframer: Optional[Any] = None
        self.fix_count = 0
        self.frames_0x1476 = 0
        self.frames_0x1477 = 0
        self.frames_0x1478 = 0
        self.last_state: str = STATE_STANDBY_DIAG_BUSY
        self.last_measurement: Optional[Dict[str, Any]] = None
        self.last_clock: Optional[Dict[str, Any]] = None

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
        record: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rss_mb, _ = measure_pipeline_rss_mb()
        snap = build_status_snapshot(
            state=state,
            reason=reason,
            device=self.device if state == STATE_LIVE_MODEM_DIAG else None,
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
                device=self.device,
                reason=reason,
            )
            self.last_state = state
        return snap

    def emit_standby(
        self,
        reason: str = "diag_fanout_inactive",
        state: str = STATE_STANDBY_DIAG_BUSY,
    ) -> Dict[str, Any]:
        """Emit a ZERO-MOCK ``STANDBY_DIAG_BUSY`` status snapshot with null coordinates."""
        return self._emit_status(state=state, reason=reason, record=None)

    def feed_diag_log(
        self,
        log_type: int,
        qc_ts_raw: int,
        log_payload: bytes,
        rx_ts: Optional[float] = None,
        qc_ts: Optional[float] = None,
        write_outputs: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Process one unpacked DIAG log frame.

        - ``0x1477`` updates ``GnssFixAggregator`` C/N0 telemetry and returns ``None``.
        - ``0x1478`` updates ``last_clock`` telemetry and returns ``None``.
        - ``0x1476`` emits a ``GnssFixAggregator`` record (``state="LIVE_MODEM_DIAG"``
          when valid, or ``state="STANDBY_NO_FIX"`` with ``null`` coords when invalid),
          and when ``write_outputs=True`` writes valid fixes to ``gnss.jsonl`` and
          updates ``status.json``.
        """
        if log_type == LOG_GNSS_SV_MEASUREMENT:
            meas = parse_diag_gnss_measurement(log_payload, qc_ts=qc_ts)
            if meas is None:
                return None
            self.frames_0x1477 += 1
            self.last_measurement = meas
            self.aggregator.feed_diag_gnss_measurement(meas)
            return None

        if log_type == LOG_GNSS_CLOCK_REPORT:
            clk = parse_diag_gnss_clock(log_payload, qc_ts=qc_ts)
            if clk is None:
                return None
            self.frames_0x1478 += 1
            self.last_clock = clk
            return None

        if log_type == LOG_GNSS_POSITION_REPORT:
            pos = parse_diag_gnss_position(log_payload, qc_ts=qc_ts)
            if pos is None:
                return None
            self.frames_0x1476 += 1
            rec = self.aggregator.feed_diag_gnss_position(pos, now_ts=rx_ts)
            if write_outputs:
                if rec.get("fix_valid"):
                    self.fix_count += 1
                    append_jsonl(self.jsonl_path, rec)
                    self._emit_status(
                        state=STATE_LIVE_MODEM_DIAG,
                        reason="verified_diag_gnss_fix",
                        record=rec,
                    )
                else:
                    self._emit_status(
                        state=STATE_STANDBY_NO_FIX,
                        reason="diag_gnss_no_fix",
                        record=rec,
                    )
            return rec

        return None

    def reset_deframer(self) -> None:
        if self._deframer is not None:
            self._deframer.reset()

    def process_hdlc_chunk(
        self,
        chunk: bytes,
        rx_ts: Optional[float] = None,
        write_outputs: bool = True,
    ) -> List[Dict[str, Any]]:
        """Deframe raw HDLC bytes from the DIAG fanout socket and decode GNSS frames."""
        deframer_cls, unpack_fn, qc_ts_fn = _load_hdlc_helpers()
        if self._deframer is None:
            self._deframer = deframer_cls()
        now = time.time() if rx_ts is None else rx_ts
        emitted: List[Dict[str, Any]] = []
        for unframed in self._deframer.feed(chunk):
            unpacked = unpack_fn(unframed)
            if unpacked is None:
                continue
            log_type, qc_ts_raw, log_payload = unpacked
            if log_type not in DIAG_GNSS_TARGET_LOG_CODES:
                continue
            try:
                qts = qc_ts_fn(qc_ts_raw)
            except Exception:
                qts = None
            rec = self.feed_diag_log(
                log_type,
                qc_ts_raw,
                log_payload,
                rx_ts=now,
                qc_ts=qts,
                write_outputs=write_outputs,
            )
            if rec is not None:
                emitted.append(rec)
        return emitted


class SelfHealingDiagGnssCapture:
    """Strictly read-only loopback DIAG fanout consumer for ``gnss_probe``.

    Maintains ``STANDBY_DIAG_BUSY`` with ``null`` coordinates whenever no fanout
    stream is active, and never opens ``/dev/diag`` or writes to the tap socket.
    """

    def __init__(
        self,
        tap_host: str = DEFAULT_TAP_HOST,
        tap_port: int = DEFAULT_TAP_PORT,
        out_dir: Path = DEFAULT_OUT_DIR,
        jsonl_name: str = DEFAULT_DIAG_GNSS_JSONL_PATH.name,
        silence_timeout_s: float = 15.0,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        modem_audit_summary: Optional[Dict[str, Any]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if tap_host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"OFFLINE-FIRST violation: tap_host must be loopback, got {tap_host!r}"
            )
        self.tap_host = tap_host
        self.tap_port = int(tap_port)
        self.out_dir = Path(out_dir)
        self.silence_timeout_s = max(0.05, float(silence_timeout_s))
        self.initial_backoff_s = max(0.01, float(initial_backoff_s))
        self.max_backoff_s = max(self.initial_backoff_s, float(max_backoff_s))
        self.sleep_fn = sleep_fn

        self.decoder = DiagGnssDecoder(
            out_dir=self.out_dir,
            device=f"diag_fanout://{self.tap_host}:{self.tap_port}",
            jsonl_name=jsonl_name,
            modem_audit_summary=modem_audit_summary,
        )
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None
        self.backoff_history: List[float] = []

    def request_stop(self, _signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _sleep_interruptible(self, seconds: float, deadline: Optional[float] = None) -> None:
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

    def run(
        self,
        duration_seconds: Optional[float] = None,
        max_cycles: Optional[int] = None,
        install_signals: bool = False,
    ) -> Dict[str, Any]:
        """Consume DIAG GNSS frames from the read-only fanout socket until stop/expiry."""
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
        last_snap = self.decoder.emit_standby(reason="diag_fanout_connecting")

        try:
            while not self._stop_event.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                cycles += 1

                sock: Optional[socket.socket] = None
                try:
                    connect_timeout = min(2.0, self.max_backoff_s)
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        connect_timeout = min(connect_timeout, rem)
                    sock = socket.create_connection(
                        (self.tap_host, self.tap_port),
                        timeout=connect_timeout,
                    )
                    self._sock = sock
                    self.decoder.reset_deframer()
                    last_activity = time.monotonic()
                    recv_timeout = min(0.5, self.silence_timeout_s / 2.0)

                    while not self._stop_event.is_set():
                        if deadline is not None:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            sock.settimeout(min(recv_timeout, rem))
                        else:
                            sock.settimeout(recv_timeout)
                        try:
                            chunk = sock.recv(65536)
                        except socket.timeout:
                            if time.monotonic() - last_activity >= self.silence_timeout_s:
                                last_snap = self.decoder.emit_standby(
                                    reason="diag_fanout_silent_timeout"
                                )
                            continue
                        except OSError:
                            break

                        if not chunk:
                            break

                        emitted = self.decoder.process_hdlc_chunk(chunk)
                        if emitted:
                            last_activity = time.monotonic()
                            backoff = self.initial_backoff_s
                            last_snap = build_status_snapshot(
                                state=self.decoder.last_state,
                                reason="diag_gnss_streaming",
                                device=self.decoder.device,
                                record=emitted[-1],
                                fix_count=self.decoder.fix_count,
                                modem_audit_summary=self.decoder.modem_audit_summary,
                            )
                        elif time.monotonic() - last_activity >= self.silence_timeout_s:
                            last_snap = self.decoder.emit_standby(
                                reason="diag_fanout_silent_timeout"
                            )
                        if duration_seconds == 0:
                            break
                    else:
                        pass

                    # Stream closed cleanly or errored -> strictly read-only STANDBY_DIAG_BUSY
                    if not self._stop_event.is_set() and (
                        deadline is None or time.monotonic() < deadline
                    ):
                        last_snap = self.decoder.emit_standby(reason="diag_fanout_disconnected")
                except OSError:
                    last_snap = self.decoder.emit_standby(reason="diag_fanout_unavailable")
                finally:
                    self._sock = None
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass

                if self._stop_event.is_set():
                    break
                if duration_seconds == 0 or (max_cycles is not None and cycles >= max_cycles):
                    break
                self._sleep_interruptible(backoff, deadline=deadline)
                backoff = min(self.max_backoff_s, backoff * 2.0)
        finally:
            if install_signals:
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)

        return last_snap


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only DIAG GNSS (0x1476-0x1478) fanout decoder for deck/lab/gnss_probe/."
    )
    parser.add_argument("--host", default=DEFAULT_TAP_HOST, help="Loopback DIAG fanout host (default: 127.0.0.1).")
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_TAP_PORT,
        help="Read-only DIAG fanout port (default: 10000).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for gnss.jsonl, status.json, and events.jsonl.",
    )
    parser.add_argument(
        "--jsonl-name",
        default=DEFAULT_DIAG_GNSS_JSONL_PATH.name,
        help="Output JSONL filename (default: gnss.jsonl).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Capture duration in seconds (0 = single check, <0 = run until SIGTERM/SIGINT).",
    )
    parser.add_argument(
        "--silence-timeout",
        type=float,
        default=15.0,
        help="Seconds without DIAG GNSS frames before transitioning to STANDBY_DIAG_BUSY.",
    )
    parser.add_argument("--json", action="store_true", help="Emit final status JSON to stdout.")
    args = parser.parse_args(argv)

    out_path = Path(args.out_dir)
    lock_path = out_path / DEFAULT_LOCK_PATH.name
    status_path = out_path / DEFAULT_STATUS_PATH.name

    if not is_opt_in_enabled():
        snap = build_status_snapshot(
            state=STATE_STANDBY_OPT_IN_DISABLED,
            reason=f"{ENV_OPT_IN}=1 is required to run DIAG GNSS fanout decoder",
            device=None,
            record=None,
            fix_count=0,
        )
        lock_fd = acquire_exclusive_lock(lock_path)
        if lock_fd is not None:
            try:
                write_json_atomic(status_path, snap)
            finally:
                release_exclusive_lock(lock_fd)
        if args.json:
            print(json.dumps(snap, indent=2, sort_keys=True))
        else:
            print(f"[GNSS-DIAG-DECODER] state={snap['state']} reason={snap['reason']}")
        return 0

    lock_fd = acquire_exclusive_lock(lock_path)
    if lock_fd is None:
        snap = build_status_snapshot(
            state=STATE_STANDBY_LOCK_CONTENTION,
            reason=f"another gnss_probe instance holds {lock_path}",
            device=None,
            record=None,
            fix_count=0,
        )
        if args.json:
            print(json.dumps(snap, indent=2, sort_keys=True))
        else:
            print(f"[GNSS-DIAG-DECODER] state={snap['state']} reason={snap['reason']}")
        return 0

    try:
        cap = SelfHealingDiagGnssCapture(
            tap_host=args.host,
            tap_port=args.port,
            out_dir=out_path,
            jsonl_name=args.jsonl_name,
            silence_timeout_s=args.silence_timeout,
        )
        duration = None if args.duration < 0 else args.duration
        snap = cap.run(duration_seconds=duration, install_signals=True)
    finally:
        release_exclusive_lock(lock_fd)

    if args.json:
        print(json.dumps(snap, indent=2, sort_keys=True))
    else:
        print(
            f"[GNSS-DIAG-DECODER] state={snap['state']} "
            f"reason={snap['reason']} fix_count={snap['fix_count']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
