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
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from . import (
    DEFAULT_NTP_BIND,
    DEFAULT_NTP_PORT,
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
)
from .io_utils import errno_name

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


def unix_to_ntp_ts(unix_s: float) -> Tuple[int, int]:
    """Convert POSIX epoch seconds to ``(ntp_sec, ntp_frac)`` 64-bit NTP timestamp."""
    if unix_s <= 0:
        return 0, 0
    ntp_float = float(unix_s) + NTP_EPOCH_DELTA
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
    clamped = max(0.0, min(65535.9999, float(seconds)))
    return int(round(clamped * 65536.0)) & 0xFFFFFFFF


def _normalize_ref_id(ref_id: str | bytes) -> bytes:
    raw = ref_id.encode("ascii", errors="ignore") if isinstance(ref_id, str) else bytes(ref_id)
    return raw[:4].ljust(4, b"\x00")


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


@dataclass
class NtpReferenceState:
    """Thread-safe snapshot of current chronometer reference state for NTP replies."""

    state: str = STATE_STANDBY
    stratum: int = NTP_STRATUM_UNSYNC
    ref_id: str = "INIT"
    offset_s: Optional[float] = None
    ref_epoch: float = 0.0


def build_ntp_reply(
    request_bytes: bytes,
    ref_state: NtpReferenceState,
    recv_unix: float,
    tx_unix: Optional[float] = None,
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
    tx_now = recv_unix if tx_unix is None else float(tx_unix)

    is_live = (
        ref_state.state in (STATE_LIVE_GNSS, STATE_LIVE_MODEM_QC)
        and ref_state.offset_s is not None
        and 1 <= ref_state.stratum < NTP_STRATUM_UNSYNC
    )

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
            recv_ts=unix_to_ntp_ts(recv_unix),
            tx_ts=unix_to_ntp_ts(tx_now),
        )
        return reply, True

    # Apply measured offset so LAN clients receive reference-aligned time even
    # when Android seccomp forces read-only kernel clock telemetry mode.
    offset_s = float(ref_state.offset_s or 0.0)
    adj_recv = recv_unix + offset_s
    adj_tx = tx_now + offset_s
    precision = -10 if ref_state.state == STATE_LIVE_GNSS else -4
    dispersion = 0.015 if ref_state.state == STATE_LIVE_GNSS else MODEM_QC_ROOT_DISPERSION_S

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
        ref_ts=unix_to_ntp_ts(ref_state.ref_epoch or adj_recv),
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
    ) -> None:
        normalized_ip, family = validate_lan_bind_address(bind_addr)
        if not (0 <= int(port) <= 65535):
            raise ValueError(f"Invalid UDP port: {port}")

        self.bind_addr = normalized_ip
        self.family = family
        self.requested_port = int(port)
        self.bound_port: Optional[int] = None
        self.clock_fn = clock_fn

        self._lock = threading.Lock()
        self._ref_state = NtpReferenceState()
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
        (``mode == "slew"``) for a ``STATE_LIVE_GNSS`` sample, subtracts the
        slewed portion (``sample_slew_us``) so ``build_ntp_reply()`` serves
        only the residual unslewed offset rather than double-applying cached
        ``offset_s`` on top of a slewing ``CLOCK_REALTIME``.
        """
        sample = fusion_result.get("sample")
        ref_epoch = float(sample.ref_epoch) if sample is not None else 0.0
        state = str(fusion_result.get("state", STATE_STANDBY))
        raw_offset = fusion_result.get("offset_s")
        effective_offset: Optional[float] = (
            float(raw_offset) if raw_offset is not None else None
        )
        if (
            effective_offset is not None
            and state == STATE_LIVE_GNSS
            and isinstance(discipline_status, dict)
            and discipline_status.get("mode") == "slew"
        ):
            if "sample_slew_us" in discipline_status:
                slewed_s = float(discipline_status["sample_slew_us"] or 0) / 1_000_000.0
                effective_offset = effective_offset - slewed_s
            elif "last_slew_us" in discipline_status:
                slewed_s = float(discipline_status["last_slew_us"] or 0) / 1_000_000.0
                effective_offset = effective_offset - slewed_s
            else:
                effective_offset = 0.0
        new_state = NtpReferenceState(
            state=state,
            stratum=int(fusion_result.get("stratum", NTP_STRATUM_UNSYNC)),
            ref_id=str(fusion_result.get("ref_id", "INIT")),
            offset_s=effective_offset,
            ref_epoch=ref_epoch,
        )
        with self._lock:
            self._ref_state = new_state

    def start(self) -> bool:
        """Bind UDP socket and launch background responder thread."""
        if self.running:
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

            recv_ts = float(self.clock_fn())
            with self._lock:
                self.queries_total += 1
                self.last_query_ts = round(recv_ts, 3)
                ref_snapshot = self._ref_state

            built = build_ntp_reply(
                data,
                ref_snapshot,
                recv_unix=recv_ts,
                tx_unix=float(self.clock_fn()),
            )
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
        self.running = False

    def status(self) -> Dict[str, Any]:
        """Return structured NTP responder telemetry."""
        with self._lock:
            return {
                "enabled": True,
                "running": self.running,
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
