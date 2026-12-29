"""RFC 5905 48-byte NTPv4 codec and opt-in local LAN UDP responder.

OFFLINE-FIRST & ZERO-MOCK guarantees:
- Zero outbound WAN requests and zero DNS lookups (bind address must be a
  numeric loopback, RFC1918/ULA private, or link-local LAN IP).
- Refuses wildcard ``0.0.0.0`` / ``::`` and public routable IP addresses.
- Defaults to unprivileged UDP port ``1123`` (optional port ``123`` when
  ``CAP_NET_BIND_SERVICE`` is available).
- Responds with valid 48-byte RFC 5905 packets:
  - ``LIVE_GNSS``: ``LI=0``, ``stratum=1``, ``ref_id=b"GNSS"``
  - ``LIVE_MODEM_QC``: ``LI=0``, ``stratum=12``, ``ref_id=b"LTE\\x00"``
  - ``STANDBY``: ``LI=3`` (unsynchronized), ``stratum=16``, ``ref_id=b"INIT"``
"""

from __future__ import annotations

import errno
import ipaddress
import math
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from . import (
    DEFAULT_MAX_DECODE_STATE_AGE_S,
    DEFAULT_MAX_GNSS_AGE_S,
    DEFAULT_NTP_BIND,
    DEFAULT_NTP_PORT,
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
)
from .discipline import DEFAULT_SLEW_RATE_PPM
from .io_utils import errno_name
from .sources import monotonic_raw_now

NTP_PACKET_LEN = 48
NTP_PACKET_FMT = "!BBBbII4sIIIIIIII"
NTP_EPOCH_DELTA = 2208988800  # 1900-01-01 to 1970-01-01 in seconds
NTP_FRAC_SCALE = float(1 << 32)

NTP_LI_NONE = 0
NTP_LI_UNSYNC = 3
NTP_MODE_CLIENT = 3
NTP_MODE_SERVER = 4
NTP_STRATUM_UNSYNC = 16
MODEM_QC_ROOT_DISPERSION_S = 2.0
NTP_HOLDOVER_DRIFT_RATE = 15e-6  # RFC 5905 PHI: 15 ppm dispersion growth
MAX_CLOCK_STEP_S = 0.25  # Demote to STANDBY if wall clock diverges from monotonic time


def unix_to_ntp_ts(unix_s: float) -> Tuple[int, int]:
    """Convert POSIX epoch seconds to ``(ntp_sec, ntp_frac)`` 64-bit NTP timestamp."""
    val = float(unix_s)
    if not math.isfinite(val) or val <= 0:
        return 0, 0
    ntp_float = val + NTP_EPOCH_DELTA
    if not math.isfinite(ntp_float):
        return 0, 0
    sec = int(ntp_float)
    frac = int((ntp_float - sec) * NTP_FRAC_SCALE) & 0xFFFFFFFF
    return sec & 0xFFFFFFFF, frac


def ntp_ts_to_unix(sec: int, frac: int) -> float:
    """Convert ``(ntp_sec, ntp_frac)`` to POSIX epoch seconds."""
    if sec == 0 and frac == 0:
        return 0.0
    return (float(sec) - NTP_EPOCH_DELTA) + (float(frac) / NTP_FRAC_SCALE)


def seconds_to_ntp_short(seconds: float) -> int:
    """Encode non-negative seconds into 32-bit NTP short format (16.16 fixed-point)."""
    val = float(seconds)
    if not math.isfinite(val):
        return 0
    clamped = max(0.0, min(65535.9999, val))
    return int(round(clamped * 65536.0)) & 0xFFFFFFFF


def _normalize_ref_id(ref_id: str | bytes) -> bytes:
    raw = ref_id.encode("ascii", errors="ignore") if isinstance(ref_id, str) else bytes(ref_id)
    return raw[:4].ljust(4, b"\x00")


def _sample_key(sample: Any) -> Optional[Tuple[Any, ...]]:
    """Build a stable identity key for ``sample``, matching ``ClockDiscipliner._sample_key``."""
    if sample is None:
        return None
    source = getattr(sample, "source", None)
    if not isinstance(source, str) or not source:
        return None
    if source == "modem_qc":
        meta = getattr(sample, "metadata", None)
        if not isinstance(meta, dict):
            meta = {}
        ts_key = meta.get("qc_offset_ts")
        if ts_key is None:
            ts_key = meta.get("mtime")
        try:
            offset_val = float(getattr(sample, "offset_s"))
        except (AttributeError, TypeError, ValueError):
            return None
        if not math.isfinite(offset_val):
            return None
        return (source, ts_key, offset_val)
    try:
        local_ts = float(getattr(sample, "local_ts"))
        ref_epoch = float(getattr(sample, "ref_epoch"))
    except (AttributeError, TypeError, ValueError):
        return None
    if not (math.isfinite(local_ts) and math.isfinite(ref_epoch)):
        return None
    return (source, local_ts, ref_epoch)


def _sample_wall_ts(sample: Any) -> Optional[float]:
    """Return the wall-clock timestamp associated with ``sample``, if finite."""
    if sample is None:
        return None
    source = getattr(sample, "source", None)
    raw_ts: Any
    if source == "modem_qc":
        meta = getattr(sample, "metadata", None)
        if not isinstance(meta, dict):
            meta = {}
        raw_ts = meta.get("qc_offset_ts")
        if raw_ts is None:
            raw_ts = meta.get("mtime")
    else:
        raw_ts = getattr(sample, "local_ts", None)
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
        return None
    val = float(raw_ts)
    return val if math.isfinite(val) else None


def encode_ntp_packet(
    *,
    li: int,
    vn: int,
    mode: int,
    stratum: int,
    poll: int = 6,
    precision: int = -10,
    root_delay: int = 0,
    root_dispersion: int = 0,
    ref_id: str | bytes = b"INIT",
    ref_ts: Tuple[int, int] = (0, 0),
    orig_ts: Tuple[int, int] = (0, 0),
    recv_ts: Tuple[int, int] = (0, 0),
    tx_ts: Tuple[int, int] = (0, 0),
) -> bytes:
    """Pack a 48-byte RFC 5905 NTP packet."""
    first_byte = ((li & 0x03) << 6) | ((vn & 0x07) << 3) | (mode & 0x07)
    packet = struct.pack(
        NTP_PACKET_FMT,
        first_byte,
        stratum & 0xFF,
        poll & 0xFF,
        max(-128, min(127, int(precision))),
        root_delay & 0xFFFFFFFF,
        root_dispersion & 0xFFFFFFFF,
        _normalize_ref_id(ref_id),
        ref_ts[0] & 0xFFFFFFFF,
        ref_ts[1] & 0xFFFFFFFF,
        orig_ts[0] & 0xFFFFFFFF,
        orig_ts[1] & 0xFFFFFFFF,
        recv_ts[0] & 0xFFFFFFFF,
        recv_ts[1] & 0xFFFFFFFF,
        tx_ts[0] & 0xFFFFFFFF,
        tx_ts[1] & 0xFFFFFFFF,
    )
    assert len(packet) == NTP_PACKET_LEN
    return packet


def decode_ntp_packet(data: bytes) -> Optional[Dict[str, Any]]:
    """Decode a 48-byte RFC 5905 NTP packet, returning ``None`` if malformed."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < NTP_PACKET_LEN:
        return None
    fields = struct.unpack(NTP_PACKET_FMT, data[:NTP_PACKET_LEN])
    first_byte = fields[0]
    li = (first_byte >> 6) & 0x03
    vn = (first_byte >> 3) & 0x07
    mode = first_byte & 0x07
    ref_ts = (fields[7], fields[8])
    orig_ts = (fields[9], fields[10])
    recv_ts = (fields[11], fields[12])
    tx_ts = (fields[13], fields[14])
    return {
        "li": li,
        "vn": vn,
        "mode": mode,
        "stratum": fields[1],
        "poll": fields[2],
        "precision": fields[3],
        "root_delay": fields[4],
        "root_dispersion": fields[5],
        "ref_id": fields[6],
        "ref_id_ascii": fields[6].rstrip(b"\x00").decode("ascii", errors="replace"),
        "ref_ts": ref_ts,
        "orig_ts": orig_ts,
        "recv_ts": recv_ts,
        "tx_ts": tx_ts,
        "ref_unix": ntp_ts_to_unix(*ref_ts),
        "orig_unix": ntp_ts_to_unix(*orig_ts),
        "recv_unix": ntp_ts_to_unix(*recv_ts),
        "tx_unix": ntp_ts_to_unix(*tx_ts),
    }


def build_client_query(tx_unix: Optional[float] = None, version: int = 4) -> bytes:
    """Build a valid 48-byte RFC 5905 NTPv4 client request (mode 3)."""
    now = time.time() if tx_unix is None else float(tx_unix)
    return encode_ntp_packet(
        li=NTP_LI_NONE,
        vn=version,
        mode=NTP_MODE_CLIENT,
        stratum=0,
        poll=6,
        precision=-10,
        ref_id=b"\x00\x00\x00\x00",
        tx_ts=unix_to_ntp_ts(now),
    )


def validate_lan_bind_address(bind_addr: str) -> Tuple[str, int]:
    """Validate that ``bind_addr`` is a numeric loopback or local LAN IP address.

    Enforces OFFLINE-FIRST: performs zero DNS lookups, rejects wildcards
    (``0.0.0.0``, ``::``), and rejects public WAN IP addresses.
    Returns ``(normalized_ip, socket_family)``.
    """
    text = str(bind_addr).strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(
            f"NTP bind address must be a numeric IP (zero DNS lookups): {bind_addr!r}"
        ) from exc

    if ip.is_unspecified:
        raise ValueError(
            f"Refusing wildcard bind address {bind_addr!r}; specify loopback or explicit LAN IP"
        )
    if ip.is_loopback:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        return str(ip), family
    if ip.is_multicast or ip.is_reserved:
        raise ValueError(f"Refusing non-unicast bind address {bind_addr!r}")
    if not (ip.is_private or ip.is_link_local):
        raise ValueError(
            f"Refusing public/WAN bind address {bind_addr!r}; only loopback or private LAN allowed"
        )

    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    return str(ip), family


def _directional_slew_bounds(
    remaining_slew_s: float,
    elapsed_mono_s: float,
    slew_rate_ppm: float = DEFAULT_SLEW_RATE_PPM,
) -> Tuple[float, float]:
    """Return directional ``(low_s, high_s)`` wall-vs-mono slew bounds."""
    if remaining_slew_s == 0.0 or elapsed_mono_s <= 0.0 or slew_rate_ppm <= 0.0:
        return 0.0, 0.0
    max_mag_s = elapsed_mono_s * (slew_rate_ppm * 1e-6)
    if remaining_slew_s > 0.0:
        return 0.0, min(remaining_slew_s, max_mag_s)
    return max(remaining_slew_s, -max_mag_s), 0.0


def _unexplained_divergence_from_interval(
    divergence_s: float,
    low_s: float,
    high_s: float,
) -> float:
    """Return signed divergence outside the directional interval ``[low_s, high_s]``."""
    if divergence_s < low_s:
        return divergence_s - low_s
    if divergence_s > high_s:
        return divergence_s - high_s
    return 0.0


@dataclass
class NtpReferenceState:
    """Thread-safe snapshot of current chronometer reference state for NTP replies."""

    state: str = STATE_STANDBY
    stratum: int = NTP_STRATUM_UNSYNC
    ref_id: str = "INIT"
    offset_s: Optional[float] = None
    ref_epoch: float = 0.0
    updated_unix: Optional[float] = None
    updated_mono: Optional[float] = None
    max_age_s: Optional[float] = None
    remaining_slew_s: float = 0.0
    slew_snapshot_mono: Optional[float] = None
    slew_rate_ppm: float = DEFAULT_SLEW_RATE_PPM


def build_ntp_reply(
    request_bytes: bytes,
    ref_state: NtpReferenceState,
    recv_unix: float,
    tx_unix: Optional[float] = None,
    recv_mono: Optional[float] = None,
) -> Optional[Tuple[bytes, bool]]:
    """Build a 48-byte RFC 5905 server reply for a client NTP query.

    Returns ``(reply_bytes, is_standby)`` or ``None`` if ``request_bytes`` is
    malformed or not a client/symmetric query.
    """
    req = decode_ntp_packet(request_bytes)
    if req is None:
        return None
    if req["mode"] not in (NTP_MODE_CLIENT, 1):  # client (3) or symmetric active (1)
        return None

    reply_vn = req["vn"] if req["vn"] in (3, 4) else 4
    orig_ts = req["tx_ts"]
    recv_now = float(recv_unix)
    tx_now = recv_now if tx_unix is None else float(tx_unix)

    offset_s = 0.0
    adj_recv = 0.0
    adj_tx = 0.0
    ref_epoch = 0.0
    holdover_age_s = 0.0

    is_live = (
        ref_state.state in (STATE_LIVE_GNSS, STATE_LIVE_MODEM_QC)
        and ref_state.offset_s is not None
        and 1 <= ref_state.stratum < NTP_STRATUM_UNSYNC
        and math.isfinite(recv_now)
        and math.isfinite(tx_now)
        and tx_now >= recv_now
    )

    if is_live:
        offset_s = float(ref_state.offset_s)  # type: ignore[arg-type]
        ref_epoch = float(ref_state.ref_epoch)
        adj_recv = recv_now + offset_s
        adj_tx = tx_now + offset_s
        if not (
            math.isfinite(offset_s)
            and math.isfinite(ref_epoch)
            and math.isfinite(adj_recv)
            and math.isfinite(adj_tx)
            and adj_recv > 0.0
            and adj_tx > 0.0
        ):
            is_live = False

    if is_live:
        max_age_s: Optional[float] = None
        if ref_state.max_age_s is not None:
            max_age_s = float(ref_state.max_age_s)
            if not (math.isfinite(max_age_s) and max_age_s >= 0.0):
                is_live = False

        raw_age_s: Optional[float] = None
        if is_live and ref_state.updated_unix is not None:
            updated_unix = float(ref_state.updated_unix)
            raw_age_s = recv_now - updated_unix
            if not (
                math.isfinite(updated_unix)
                and math.isfinite(raw_age_s)
                and raw_age_s >= 0.0
            ):
                is_live = False

        updated_mono: Optional[float] = None
        if is_live and ref_state.updated_mono is not None:
            updated_mono = float(ref_state.updated_mono)
            if not math.isfinite(updated_mono):
                is_live = False

        recv_mono_now: Optional[float] = None
        if is_live and recv_mono is not None:
            recv_mono_now = float(recv_mono)
            if not math.isfinite(recv_mono_now):
                is_live = False

        remaining_slew_s = 0.0
        slew_snapshot_mono: Optional[float] = None
        slew_rate_ppm = DEFAULT_SLEW_RATE_PPM
        if is_live:
            try:
                remaining_slew_s = float(ref_state.remaining_slew_s)
                slew_rate_ppm = float(ref_state.slew_rate_ppm)
                if ref_state.slew_snapshot_mono is not None:
                    slew_snapshot_mono = float(ref_state.slew_snapshot_mono)
            except (TypeError, ValueError):
                is_live = False
            else:
                if not (
                    math.isfinite(remaining_slew_s)
                    and math.isfinite(slew_rate_ppm)
                    and slew_rate_ppm >= 0.0
                    and (slew_snapshot_mono is None or math.isfinite(slew_snapshot_mono))
                ):
                    is_live = False

        if is_live:
            if updated_mono is not None and recv_mono_now is not None:
                mono_age_s = recv_mono_now - updated_mono
                if not (math.isfinite(mono_age_s) and mono_age_s >= 0.0):
                    is_live = False
                elif max_age_s is not None and mono_age_s > max_age_s:
                    is_live = False
                elif raw_age_s is not None:
                    slew_elapsed_s = (
                        recv_mono_now - slew_snapshot_mono
                        if slew_snapshot_mono is not None
                        else mono_age_s
                    )
                    low_s, high_s = _directional_slew_bounds(
                        remaining_slew_s,
                        max(0.0, slew_elapsed_s),
                        slew_rate_ppm,
                    )
                    unexplained_s = _unexplained_divergence_from_interval(
                        raw_age_s - mono_age_s,
                        low_s,
                        high_s,
                    )
                    if abs(unexplained_s) > MAX_CLOCK_STEP_S:
                        is_live = False
                    else:
                        holdover_age_s = mono_age_s
                else:
                    holdover_age_s = mono_age_s
            else:
                if max_age_s is not None:
                    if raw_age_s is None or raw_age_s > max_age_s:
                        is_live = False
                    else:
                        holdover_age_s = raw_age_s
                elif raw_age_s is not None:
                    holdover_age_s = raw_age_s

    if not is_live:
        reply = encode_ntp_packet(
            li=NTP_LI_UNSYNC,
            vn=reply_vn,
            mode=NTP_MODE_SERVER,
            stratum=NTP_STRATUM_UNSYNC,
            poll=req["poll"] or 6,
            precision=0,
            root_delay=0,
            root_dispersion=0,
            ref_id=b"INIT",
            ref_ts=(0, 0),
            orig_ts=orig_ts,
            recv_ts=unix_to_ntp_ts(recv_now),
            tx_ts=unix_to_ntp_ts(tx_now),
        )
        return reply, True

    # Apply measured offset so LAN clients receive reference-aligned time even
    # when Android seccomp forces read-only kernel clock telemetry mode.
    precision = -10 if ref_state.state == STATE_LIVE_GNSS else -4
    base_dispersion = (
        0.015 if ref_state.state == STATE_LIVE_GNSS else MODEM_QC_ROOT_DISPERSION_S
    )
    dispersion = base_dispersion + (holdover_age_s * NTP_HOLDOVER_DRIFT_RATE)

    reply = encode_ntp_packet(
        li=NTP_LI_NONE,
        vn=reply_vn,
        mode=NTP_MODE_SERVER,
        stratum=ref_state.stratum,
        poll=req["poll"] or 6,
        precision=precision,
        root_delay=0,
        root_dispersion=seconds_to_ntp_short(dispersion),
        ref_id=ref_state.ref_id,
        ref_ts=unix_to_ntp_ts(ref_epoch if ref_epoch > 0.0 else adj_recv),
        orig_ts=orig_ts,
        recv_ts=unix_to_ntp_ts(adj_recv),
        tx_ts=unix_to_ntp_ts(adj_tx),
    )
    return reply, False


class LanNtpServer:
    """Opt-in local LAN NTPv4 UDP responder with clean thread lifecycle."""

    def __init__(
        self,
        bind_addr: str = DEFAULT_NTP_BIND,
        port: int = DEFAULT_NTP_PORT,
        clock_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = monotonic_raw_now,
        max_gnss_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
        max_decode_state_age_s: float = DEFAULT_MAX_DECODE_STATE_AGE_S,
    ) -> None:
        normalized_ip, family = validate_lan_bind_address(bind_addr)
        if not (0 <= int(port) <= 65535):
            raise ValueError(f"Invalid UDP port: {port}")

        self.bind_addr = normalized_ip
        self.family = family
        self.requested_port = int(port)
        self.bound_port: Optional[int] = None
        self.clock_fn = clock_fn
        self.monotonic_fn = monotonic_fn
        self.max_gnss_age_s = float(max_gnss_age_s)
        self.max_decode_state_age_s = float(max_decode_state_age_s)

        self._lock = threading.Lock()
        self._ref_state = NtpReferenceState()
        self._anchor_sample_key: Optional[Tuple[Any, ...]] = None
        self._anchor_updated_unix: Optional[float] = None
        self._anchor_updated_mono: Optional[float] = None
        self._anchor_wall_minus_mono: Optional[float] = None
        self._anchor_absorbed_slew_s: float = 0.0
        self._anchor_cumulative_absorbed_slew_s: Optional[float] = None
        self._last_wall_minus_mono: Optional[float] = None
        self._last_mono_ts: Optional[float] = None
        self._last_absorbed_slew_s: float = 0.0
        self._last_cumulative_absorbed_slew_s: Optional[float] = None
        self._last_remaining_slew_s: float = 0.0
        self._step_mono: Optional[float] = None
        self._tainted_sample_key: Optional[Tuple[Any, ...]] = None
        self._tainted_sample_keys: set[Tuple[Any, ...]] = set()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self.running = False
        self.last_errno: int = 0
        self.last_errno_name: Optional[str] = None
        self.last_error: Optional[str] = None
        self.queries_total = 0
        self.queries_valid = 0
        self.queries_malformed = 0
        self.responses_sent = 0
        self.responses_standby = 0
        self.last_query_ts: Optional[float] = None

    def update_reference(
        self,
        fusion_result: Dict[str, Any],
        discipline_status: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Update the live time reference snapshot served to LAN clients.

        When ``discipline_status`` reports active kernel slewing
        (``mode == "slew"``) for a ``STATE_LIVE_GNSS`` sample and includes
        ``absorbed_slew_us``, subtracts only the absorbed portion so
        ``build_ntp_reply()`` serves the unabsorbed residual offset across the
        gradual kernel slew window without double-applying converged slew.
        """
        sample = fusion_result.get("sample")
        state = str(fusion_result.get("state", STATE_STANDBY))
        raw_offset = fusion_result.get("offset_s")

        try:
            ref_epoch = float(sample.ref_epoch) if sample is not None else 0.0
        except (TypeError, ValueError):
            ref_epoch = float("nan")

        if raw_offset is not None:
            try:
                effective_offset: Optional[float] = float(raw_offset)
            except (TypeError, ValueError):
                effective_offset = float("nan")
        else:
            effective_offset = None

        demote_standby = not math.isfinite(ref_epoch)
        if effective_offset is not None and not math.isfinite(effective_offset):
            demote_standby = True

        absorbed_slew_s: Optional[float] = None
        cumulative_absorbed_slew_s: Optional[float] = None
        remaining_slew_s: float = 0.0
        if not demote_standby and isinstance(discipline_status, dict):
            if (
                effective_offset is not None
                and state == STATE_LIVE_GNSS
                and discipline_status.get("mode") == "slew"
                and "absorbed_slew_us" in discipline_status
            ):
                raw_absorbed = discipline_status["absorbed_slew_us"]
                try:
                    absorbed_us = 0.0 if raw_absorbed is None else float(raw_absorbed)
                except (TypeError, ValueError):
                    absorbed_us = float("nan")
                if not math.isfinite(absorbed_us):
                    demote_standby = True
                else:
                    absorbed_slew_s = absorbed_us / 1_000_000.0
                    effective_offset = effective_offset - absorbed_slew_s
                    if not math.isfinite(effective_offset):
                        demote_standby = True

            if (
                not demote_standby
                and "cumulative_absorbed_slew_us" in discipline_status
                and discipline_status["cumulative_absorbed_slew_us"] is not None
            ):
                raw_cum = discipline_status["cumulative_absorbed_slew_us"]
                try:
                    cum_us = float(raw_cum)
                except (TypeError, ValueError):
                    cum_us = float("nan")
                if not math.isfinite(cum_us):
                    demote_standby = True
                else:
                    cumulative_absorbed_slew_s = cum_us / 1_000_000.0

            if (
                not demote_standby
                and "remaining_slew_us" in discipline_status
                and discipline_status["remaining_slew_us"] is not None
            ):
                raw_rem = discipline_status["remaining_slew_us"]
                try:
                    rem_us = float(raw_rem)
                except (TypeError, ValueError):
                    rem_us = float("nan")
                if not math.isfinite(rem_us):
                    demote_standby = True
                else:
                    remaining_slew_s = rem_us / 1_000_000.0

        if demote_standby:
            with self._lock:
                self._ref_state = NtpReferenceState()
            return

        is_live_state = state in (STATE_LIVE_GNSS, STATE_LIVE_MODEM_QC)
        try:
            now_ts = float(self.clock_fn())
        except (TypeError, ValueError):
            now_ts = float("nan")
        try:
            mono_ts = float(self.monotonic_fn())
        except (TypeError, ValueError):
            mono_ts = float("nan")

        if not (math.isfinite(now_ts) and math.isfinite(mono_ts)):
            with self._lock:
                self._ref_state = NtpReferenceState()
            return

        wall_minus_mono = now_ts - mono_ts
        if not math.isfinite(wall_minus_mono):
            with self._lock:
                self._ref_state = NtpReferenceState()
            return

        def _detect_wall_step(
            *,
            same_sample_flag: bool,
            current_sample_absorbed_s: float,
        ) -> bool:
            if self._last_wall_minus_mono is None:
                return False
            wall_delta_s = wall_minus_mono - self._last_wall_minus_mono
            if (
                cumulative_absorbed_slew_s is not None
                and self._last_cumulative_absorbed_slew_s is not None
            ):
                slew_delta_s = (
                    cumulative_absorbed_slew_s - self._last_cumulative_absorbed_slew_s
                )
                return abs(wall_delta_s - slew_delta_s) > MAX_CLOCK_STEP_S
            if same_sample_flag and absorbed_slew_s is not None:
                slew_delta_s = current_sample_absorbed_s - self._last_absorbed_slew_s
                return abs(wall_delta_s - slew_delta_s) > MAX_CLOCK_STEP_S
            elapsed_mono_s = (
                max(0.0, mono_ts - self._last_mono_ts)
                if self._last_mono_ts is not None
                else 0.0
            )
            low_s, high_s = _directional_slew_bounds(
                self._last_remaining_slew_s,
                elapsed_mono_s,
                DEFAULT_SLEW_RATE_PPM,
            )
            unexplained_s = _unexplained_divergence_from_interval(
                wall_delta_s,
                low_s,
                high_s,
            )
            return abs(unexplained_s) > MAX_CLOCK_STEP_S

        if not is_live_state:
            with self._lock:
                if _detect_wall_step(
                    same_sample_flag=False,
                    current_sample_absorbed_s=0.0,
                ):
                    self._step_mono = mono_ts
                    if self._anchor_sample_key is not None:
                        self._tainted_sample_key = self._anchor_sample_key
                        self._tainted_sample_keys.add(self._anchor_sample_key)
                    self._anchor_sample_key = None
                    self._anchor_updated_unix = None
                    self._anchor_updated_mono = None
                    self._anchor_wall_minus_mono = None
                    self._anchor_absorbed_slew_s = 0.0
                    self._anchor_cumulative_absorbed_slew_s = None
                    self._last_absorbed_slew_s = 0.0
                self._last_wall_minus_mono = wall_minus_mono
                self._last_mono_ts = mono_ts
                self._last_cumulative_absorbed_slew_s = cumulative_absorbed_slew_s
                self._last_remaining_slew_s = remaining_slew_s
                self._ref_state = NtpReferenceState(
                    state=state,
                    stratum=int(fusion_result.get("stratum", NTP_STRATUM_UNSYNC)),
                    ref_id=str(fusion_result.get("ref_id", "INIT")),
                    offset_s=effective_offset,
                    ref_epoch=ref_epoch,
                    remaining_slew_s=remaining_slew_s,
                    slew_snapshot_mono=mono_ts,
                    slew_rate_ppm=DEFAULT_SLEW_RATE_PPM,
                )
            return

        sample_age_s = 0.0
        if sample is not None:
            raw_age = getattr(sample, "age_s", 0.0)
            if (
                isinstance(raw_age, (int, float))
                and not isinstance(raw_age, bool)
                and math.isfinite(float(raw_age))
            ):
                sample_age_s = max(0.0, float(raw_age))

        sample_key = _sample_key(sample)
        sample_wall_ts = _sample_wall_ts(sample)
        max_age_s = (
            self.max_gnss_age_s
            if state == STATE_LIVE_GNSS
            else self.max_decode_state_age_s
        )

        with self._lock:
            same_sample = (
                sample_key is not None and sample_key == self._anchor_sample_key
            )
            if absorbed_slew_s is not None:
                current_absorbed_slew_s = absorbed_slew_s
            elif same_sample:
                current_absorbed_slew_s = self._last_absorbed_slew_s
            else:
                current_absorbed_slew_s = 0.0

            step_detected = _detect_wall_step(
                same_sample_flag=same_sample,
                current_sample_absorbed_s=current_absorbed_slew_s,
            )

            if (
                not step_detected
                and same_sample
                and self._anchor_wall_minus_mono is not None
            ):
                if (
                    cumulative_absorbed_slew_s is not None
                    and self._anchor_cumulative_absorbed_slew_s is not None
                ):
                    anchor_slew_delta_s = (
                        cumulative_absorbed_slew_s
                        - self._anchor_cumulative_absorbed_slew_s
                    )
                else:
                    anchor_slew_delta_s = (
                        current_absorbed_slew_s - self._anchor_absorbed_slew_s
                    )
                anchor_unexplained_s = (
                    (wall_minus_mono - self._anchor_wall_minus_mono)
                    - anchor_slew_delta_s
                )
                if abs(anchor_unexplained_s) > MAX_CLOCK_STEP_S:
                    step_detected = True

            if step_detected:
                self._step_mono = mono_ts
                if self._anchor_sample_key is not None:
                    self._tainted_sample_key = self._anchor_sample_key
                    self._tainted_sample_keys.add(self._anchor_sample_key)
                self._anchor_sample_key = None
                self._anchor_updated_unix = None
                self._anchor_updated_mono = None
                self._anchor_wall_minus_mono = None
                self._anchor_absorbed_slew_s = 0.0
                self._anchor_cumulative_absorbed_slew_s = None
                same_sample = False

            self._last_wall_minus_mono = wall_minus_mono
            self._last_mono_ts = mono_ts
            self._last_absorbed_slew_s = current_absorbed_slew_s
            self._last_cumulative_absorbed_slew_s = cumulative_absorbed_slew_s
            self._last_remaining_slew_s = remaining_slew_s

            if self._step_mono is not None:
                elapsed_since_step_s = mono_ts - self._step_mono
                is_tainted = (
                    sample_key is not None
                    and (
                        sample_key == self._tainted_sample_key
                        or sample_key in self._tainted_sample_keys
                    )
                )
                is_pre_step_age = (
                    elapsed_since_step_s < 0.0
                    or sample_age_s > (elapsed_since_step_s + MAX_CLOCK_STEP_S)
                )
                is_future_skewed = (
                    sample_wall_ts is not None
                    and sample_wall_ts > (now_ts + MAX_CLOCK_STEP_S)
                )
                if is_tainted or is_pre_step_age or is_future_skewed:
                    if sample_key is not None and len(self._tainted_sample_keys) < 64:
                        self._tainted_sample_keys.add(sample_key)
                    self._ref_state = NtpReferenceState()
                    return
                self._step_mono = None
                self._tainted_sample_key = None
                self._tainted_sample_keys.clear()

            if (
                same_sample
                and self._anchor_updated_unix is not None
                and self._anchor_updated_mono is not None
            ):
                if (
                    cumulative_absorbed_slew_s is not None
                    and self._anchor_cumulative_absorbed_slew_s is not None
                ):
                    anchor_slew_progress_s = (
                        cumulative_absorbed_slew_s
                        - self._anchor_cumulative_absorbed_slew_s
                    )
                else:
                    anchor_slew_progress_s = (
                        current_absorbed_slew_s - self._anchor_absorbed_slew_s
                    )
                updated_mono = self._anchor_updated_mono
                updated_unix = self._anchor_updated_unix + anchor_slew_progress_s
            else:
                updated_unix = now_ts - sample_age_s
                updated_mono = mono_ts - sample_age_s
                if math.isfinite(updated_unix) and math.isfinite(updated_mono):
                    self._anchor_sample_key = sample_key
                    self._anchor_updated_unix = updated_unix
                    self._anchor_updated_mono = updated_mono
                    self._anchor_wall_minus_mono = wall_minus_mono
                    self._anchor_absorbed_slew_s = current_absorbed_slew_s
                    self._anchor_cumulative_absorbed_slew_s = cumulative_absorbed_slew_s

            if not (math.isfinite(updated_unix) and math.isfinite(updated_mono)):
                self._ref_state = NtpReferenceState()
                return

            self._ref_state = NtpReferenceState(
                state=state,
                stratum=int(fusion_result.get("stratum", NTP_STRATUM_UNSYNC)),
                ref_id=str(fusion_result.get("ref_id", "INIT")),
                offset_s=effective_offset,
                ref_epoch=ref_epoch,
                updated_unix=updated_unix,
                updated_mono=updated_mono,
                max_age_s=max_age_s,
                remaining_slew_s=remaining_slew_s,
                slew_snapshot_mono=mono_ts,
                slew_rate_ppm=DEFAULT_SLEW_RATE_PPM,
            )

    def start(self) -> bool:
        """Bind UDP socket and launch background responder thread."""
        with self._lock:
            if self.running and self._thread is not None and self._thread.is_alive():
                return True
        self._stop_event.clear()
        sock = socket.socket(self.family, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_addr, self.requested_port))
            sock.setblocking(False)
            self.bound_port = int(sock.getsockname()[1])
        except OSError as exc:
            code = exc.errno or errno.EACCES
            self.last_errno = code
            self.last_errno_name = errno_name(code)
            self.last_error = str(exc)
            try:
                sock.close()
            except OSError:
                pass
            return False

        self._sock = sock
        with self._lock:
            self.running = True
            self.last_errno = 0
            self.last_errno_name = None
            self.last_error = None
            self._thread = threading.Thread(
                target=self._serve_loop,
                name="chronometer-lan-ntp",
                daemon=True,
            )
        self._thread.start()
        return True

    def _serve_loop(self) -> None:
        try:
            sock = self._sock
            if sock is None:
                return
            while not self._stop_event.is_set():
                try:
                    readable, _, _ = select.select([sock], [], [], 0.2)
                except (OSError, ValueError):
                    break
                if not readable:
                    continue
                try:
                    data, peer = sock.recvfrom(512)
                except BlockingIOError:
                    continue
                except OSError:
                    break

                with self._lock:
                    self.queries_total += 1
                    ref_snapshot = self._ref_state

                try:
                    recv_ts = float(self.clock_fn())
                    recv_mono = float(self.monotonic_fn())
                    if math.isfinite(recv_ts):
                        with self._lock:
                            self.last_query_ts = round(recv_ts, 3)

                    built = build_ntp_reply(
                        data,
                        ref_snapshot,
                        recv_unix=recv_ts,
                        tx_unix=float(self.clock_fn()),
                        recv_mono=recv_mono,
                    )
                except Exception as exc:
                    with self._lock:
                        self.last_error = str(exc)
                    continue

                if built is None:
                    with self._lock:
                        self.queries_malformed += 1
                    continue

                reply_bytes, is_standby = built
                try:
                    sock.sendto(reply_bytes, peer)
                    with self._lock:
                        self.queries_valid += 1
                        self.responses_sent += 1
                        if is_standby:
                            self.responses_standby += 1
                except OSError as exc:
                    with self._lock:
                        self.last_errno = exc.errno or errno.EIO
                        self.last_errno_name = errno_name(self.last_errno)
                        self.last_error = str(exc)
        finally:
            with self._lock:
                self.running = False

    def stop(self) -> None:
        """Stop responder thread and close UDP socket cleanly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        with self._lock:
            self.running = False

    def status(self) -> Dict[str, Any]:
        """Return structured NTP responder telemetry."""
        with self._lock:
            is_alive = self._thread is not None and self._thread.is_alive()
            return {
                "enabled": True,
                "running": bool(self.running and is_alive),
                "bind": self.bind_addr,
                "port": self.bound_port if self.bound_port is not None else self.requested_port,
                "queries_total": self.queries_total,
                "queries_valid": self.queries_valid,
                "queries_malformed": self.queries_malformed,
                "responses_sent": self.responses_sent,
                "responses_standby": self.responses_standby,
                "last_query_ts": self.last_query_ts,
                "last_errno": self.last_errno,
                "last_errno_name": self.last_errno_name,
                "last_error": self.last_error,
            }
