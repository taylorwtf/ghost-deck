#!/usr/bin/env python3
"""Qualcomm QMI LOC (service_id=0x10) GNSS capture backend over qmux_gps / smdcntl.

Reuses QMUX framing and transport primitives from
``deck/lab/modem_ctrl_probe/qmi_qmux.py`` and ``/proc`` holder checks from
``deck/lab/modem_ctrl_probe/inventory.py``.

Operating rules:
- NEVER opens ``/dev/diag`` (works concurrently with ``lte_watch.py``).
- NEVER opens a ``/dev/smdcntl*`` node held by another process in ``/proc``.
- Allocates a ``QMI_LOC`` (``0x10``) client ID, registers for position + GNSS
  satellite reports (``QMI_LOC_REG_EVENTS_REQ``), starts 1 Hz periodic fixes
  (``QMI_LOC_START_REQ``), and always sends ``QMI_LOC_STOP_REQ`` plus
  ``QMI_CTL_RELEASE_CLIENT_ID`` on shutdown.
- ZERO-MOCK: never fabricates coordinates when the modem reports no fix.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import errno
import glob
import math
import os
import signal
import socket
import stat
import struct
import sys
import threading
import time
from datetime import datetime, timezone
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
    STATE_LIVE_MODEM_QMI_LOC,
    STATE_STANDBY_NO_FIX,
    STATE_STANDBY_NO_QMI_LOC,
    STATE_STANDBY_QMI_LOC_PERM_DENIED,
)
from deck.lab.gnss_probe.io_utils import (
    append_jsonl,
    measure_pipeline_rss_mb,
    utc_iso,
    write_json_atomic,
)
from deck.lab.gnss_probe.modem_audit import DEFAULT_QMUX_PATHS
from deck.lab.gnss_probe.nmea_capture import GnssFixAggregator, build_status_snapshot
from deck.lab.modem_ctrl_probe.inventory import find_node_holders
from deck.lab.modem_ctrl_probe.qmi_qmux import (
    QMI_CTL_GET_CLIENT_ID,
    QMI_CTL_RELEASE_CLIENT_ID,
    QMI_SVC_CTL,
    QMI_SVC_FLAG_INDICATION,
    QmiClientSession,
    QmuxTransport,
    decode_qmux_frame,
    decode_tlvs,
    encode_qmux_frame,
    encode_tlv,
)

# ---------------------------------------------------------------------------
# QMI LOC (service_id=0x10) protocol constants
# ---------------------------------------------------------------------------

QMI_SVC_LOC = 0x10

# Message IDs
QMI_LOC_REG_EVENTS_REQ = 0x0021
QMI_LOC_START_REQ = 0x0022
QMI_LOC_STOP_REQ = 0x0023
QMI_LOC_EVENT_POSITION_REPORT_IND = 0x0024
QMI_LOC_EVENT_GNSS_SV_INFO_IND = 0x0025

# Event registration bitmask flags (TLV 0x01 in QMI_LOC_REG_EVENTS_REQ, uint64 LE)
QMI_LOC_EVENT_MASK_POSITION_REPORT = 0x0000000000000001
QMI_LOC_EVENT_MASK_GNSS_SV_INFO = 0x0000000000000002
QMI_LOC_DEFAULT_EVENT_MASK = (
    QMI_LOC_EVENT_MASK_POSITION_REPORT | QMI_LOC_EVENT_MASK_GNSS_SV_INFO
)

# QMI_LOC_START_REQ recurrence values (TLV 0x10, uint32 LE)
QMI_LOC_FIX_RECURRENCE_PERIODIC = 1
QMI_LOC_FIX_RECURRENCE_SINGLE = 2

# QMI_LOC_EVENT_POSITION_REPORT_IND sessionStatus values (TLV 0x01, uint32 LE)
QMI_LOC_SESS_STATUS_SUCCESS = 0
QMI_LOC_SESS_STATUS_IN_PROGRESS = 1
QMI_LOC_SESS_STATUS_GENERAL_FAILURE = 2
QMI_LOC_SESS_STATUS_TIMEOUT = 3
QMI_LOC_SESS_STATUS_USER_END = 4
QMI_LOC_SESS_STATUS_BAD_PARAMETER = 5
QMI_LOC_SESS_STATUS_PHONE_OFFLINE = 6
QMI_LOC_SESS_STATUS_ENGINE_LOCKED = 7

# Position report TLV types
TLV_POS_SESSION_STATUS = 0x01
TLV_POS_SESSION_ID = 0x02
TLV_POS_LATITUDE = 0x10
TLV_POS_LONGITUDE = 0x11
TLV_POS_HOR_UNC_CIRCULAR = 0x12
TLV_POS_ALT_ELLIPSOID = 0x15
TLV_POS_ALT_MSL = 0x16
TLV_POS_TIMESTAMP_UTC = 0x1F
TLV_POS_DOP = 0x22
TLV_POS_SV_USED_LIST = 0x26

# GNSS SV info indication TLV types & struct layout (qmiLocSvInfoStructT_v02, 28 bytes)
TLV_SV_ALTITUDE_ASSUMED = 0x01
TLV_SV_LIST = 0x10
QMI_LOC_SV_INFO_VALID_SNR = 0x00000040
QMI_LOC_SV_INFO_STRUCT = struct.Struct("<IIHBIBfff")

DEFAULT_FIX_INTERVAL_MS = 1000
DEFAULT_SESSION_ID = 1
DEFAULT_QMI_LOC_TIMEOUT = 2.0


# ---------------------------------------------------------------------------
# Pure QMI LOC TLV decoders
# ---------------------------------------------------------------------------


def _format_utc_ms(timestamp_ms: int) -> Optional[str]:
    """Convert Unix epoch milliseconds to ISO-8601 UTC string."""
    if timestamp_ms <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def parse_qmi_loc_position_ind(decoded: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Decode a ``QMI_LOC_EVENT_POSITION_REPORT_IND`` (``0x0024``) frame dict.

    Enforces ZERO-MOCK: ``fix_valid`` is True only when ``sessionStatus == 0``
    (``SUCCESS``) and finite, in-range ``latitude``/``longitude`` TLVs are present.
    Otherwise ``lat``, ``lon``, and ``alt`` are strictly ``None``.
    """
    if (
        decoded.get("service_type") != QMI_SVC_LOC
        or decoded.get("msg_id") != QMI_LOC_EVENT_POSITION_REPORT_IND
    ):
        return None

    tlvs: Dict[int, bytes] = decoded.get("tlvs") or {}
    if TLV_POS_SESSION_STATUS not in tlvs or len(tlvs[TLV_POS_SESSION_STATUS]) < 4:
        return None

    (session_status,) = struct.unpack_from("<I", tlvs[TLV_POS_SESSION_STATUS], 0)
    session_id: Optional[int] = None
    if TLV_POS_SESSION_ID in tlvs and len(tlvs[TLV_POS_SESSION_ID]) >= 1:
        session_id = tlvs[TLV_POS_SESSION_ID][0]

    lat: Optional[float] = None
    if TLV_POS_LATITUDE in tlvs and len(tlvs[TLV_POS_LATITUDE]) >= 8:
        (raw_lat,) = struct.unpack_from("<d", tlvs[TLV_POS_LATITUDE], 0)
        if math.isfinite(raw_lat) and -90.0 <= raw_lat <= 90.0:
            lat = round(raw_lat, 7)

    lon: Optional[float] = None
    if TLV_POS_LONGITUDE in tlvs and len(tlvs[TLV_POS_LONGITUDE]) >= 8:
        (raw_lon,) = struct.unpack_from("<d", tlvs[TLV_POS_LONGITUDE], 0)
        if math.isfinite(raw_lon) and -180.0 <= raw_lon <= 180.0:
            lon = round(raw_lon, 7)

    alt: Optional[float] = None
    if TLV_POS_ALT_MSL in tlvs and len(tlvs[TLV_POS_ALT_MSL]) >= 4:
        (raw_alt,) = struct.unpack_from("<f", tlvs[TLV_POS_ALT_MSL], 0)
        if math.isfinite(raw_alt):
            alt = round(raw_alt, 3)
    elif TLV_POS_ALT_ELLIPSOID in tlvs and len(tlvs[TLV_POS_ALT_ELLIPSOID]) >= 4:
        (raw_alt,) = struct.unpack_from("<f", tlvs[TLV_POS_ALT_ELLIPSOID], 0)
        if math.isfinite(raw_alt):
            alt = round(raw_alt, 3)

    utc_time: Optional[str] = None
    if TLV_POS_TIMESTAMP_UTC in tlvs and len(tlvs[TLV_POS_TIMESTAMP_UTC]) >= 8:
        (ts_ms,) = struct.unpack_from("<Q", tlvs[TLV_POS_TIMESTAMP_UTC], 0)
        utc_time = _format_utc_ms(ts_ms)

    hdop: Optional[float] = None
    if TLV_POS_DOP in tlvs and len(tlvs[TLV_POS_DOP]) >= 12:
        _pdop, raw_hdop, _vdop = struct.unpack_from("<fff", tlvs[TLV_POS_DOP], 0)
        if math.isfinite(raw_hdop) and raw_hdop >= 0.0:
            hdop = round(raw_hdop, 2)

    sats: Optional[int] = None
    sv_used_ids: List[int] = []
    if TLV_POS_SV_USED_LIST in tlvs and len(tlvs[TLV_POS_SV_USED_LIST]) >= 1:
        raw_sv = tlvs[TLV_POS_SV_USED_LIST]
        sv_count = raw_sv[0]
        max_avail = (len(raw_sv) - 1) // 2
        actual = min(sv_count, max_avail)
        for idx in range(actual):
            (sv_id,) = struct.unpack_from("<H", raw_sv, 1 + idx * 2)
            sv_used_ids.append(sv_id)
        sats = actual

    fix_valid = (
        session_status == QMI_LOC_SESS_STATUS_SUCCESS
        and lat is not None
        and lon is not None
    )
    if not fix_valid:
        lat = None
        lon = None
        alt = None

    return {
        "protocol": "QMI_LOC_POSITION_REPORT",
        "session_status": session_status,
        "session_id": session_id,
        "fix_valid": fix_valid,
        "utc_time": utc_time,
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "sats": sats,
        "sv_used_ids": sv_used_ids,
        "hdop": hdop,
    }


def parse_qmi_loc_sv_info_ind(decoded: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Decode a ``QMI_LOC_EVENT_GNSS_SV_INFO_IND`` (``0x0025``) frame dict."""
    if (
        decoded.get("service_type") != QMI_SVC_LOC
        or decoded.get("msg_id") != QMI_LOC_EVENT_GNSS_SV_INFO_IND
    ):
        return None

    tlvs: Dict[int, bytes] = decoded.get("tlvs") or {}
    cn0_values: List[float] = []
    satellites: List[Dict[str, Any]] = []

    if TLV_SV_LIST in tlvs and len(tlvs[TLV_SV_LIST]) >= 1:
        raw = tlvs[TLV_SV_LIST]
        count = raw[0]
        entry_size = QMI_LOC_SV_INFO_STRUCT.size
        max_avail = (len(raw) - 1) // entry_size
        for idx in range(min(count, max_avail)):
            offset = 1 + idx * entry_size
            (
                valid_mask,
                system,
                sv_id,
                health_status,
                sv_status,
                sv_info_mask,
                elevation,
                azimuth,
                snr,
            ) = QMI_LOC_SV_INFO_STRUCT.unpack_from(raw, offset)
            snr_val: Optional[float] = None
            if (
                (valid_mask & QMI_LOC_SV_INFO_VALID_SNR)
                and math.isfinite(snr)
                and snr > 0.0
            ):
                snr_val = round(float(snr), 2)
                cn0_values.append(snr_val)
            satellites.append(
                {
                    "sv_id": sv_id,
                    "system": system,
                    "sv_status": sv_status,
                    "health_status": health_status,
                    "sv_info_mask": sv_info_mask,
                    "elevation": round(float(elevation), 2) if math.isfinite(elevation) else None,
                    "azimuth": round(float(azimuth), 2) if math.isfinite(azimuth) else None,
                    "cn0": snr_val,
                }
            )

    cn0_mean = round(sum(cn0_values) / len(cn0_values), 2) if cn0_values else None
    return {
        "protocol": "QMI_LOC_GNSS_SV_INFO",
        "satellites": satellites,
        "cn0_values": cn0_values,
        "cn0_mean": cn0_mean,
        "cn0_sv_count": len(cn0_values),
    }


def decode_qmi_loc_indication(frame: bytes) -> Optional[Dict[str, Any]]:
    """Decode a raw QMUX frame if it is a supported ``QMI_LOC`` indication."""
    decoded = decode_qmux_frame(frame)
    if (
        decoded.get("service_type") != QMI_SVC_LOC
        or decoded.get("sdu_flags") != QMI_SVC_FLAG_INDICATION
    ):
        return None
    msg_id = decoded.get("msg_id")
    if msg_id == QMI_LOC_EVENT_POSITION_REPORT_IND:
        return parse_qmi_loc_position_ind(decoded)
    if msg_id == QMI_LOC_EVENT_GNSS_SV_INFO_IND:
        return parse_qmi_loc_sv_info_ind(decoded)
    return None


# ---------------------------------------------------------------------------
# Endpoint discovery (qmux_gps socket or unheld /dev/smdcntl* node)
# ---------------------------------------------------------------------------


def _resolve_socket_in_dir(dir_path: str) -> Optional[str]:
    """Return the connect socket inside a ``qmux_gps`` directory if present."""
    preferred = os.path.join(dir_path, "qmux_connect_socket")
    try:
        st = os.lstat(preferred)
        if stat.S_ISSOCK(st.st_mode):
            return preferred
    except OSError:
        pass

    try:
        entries = sorted(os.listdir(dir_path))
    except OSError:
        return None
    for name in entries:
        cand = os.path.join(dir_path, name)
        try:
            st = os.lstat(cand)
        except OSError:
            continue
        if stat.S_ISSOCK(st.st_mode):
            return cand
    return None


def discover_qmi_loc_endpoint(
    qmux_paths: Sequence[str] = DEFAULT_QMUX_PATHS,
    dev_root: str = "/dev",
    proc_root: str = "/proc",
    access_fn: Callable[[str, int], bool] = os.access,
    device_override: Optional[str] = None,
    self_pid: Optional[int] = None,
) -> Tuple[Optional[str], bool, str]:
    """Discover a usable QMI LOC endpoint without touching ``/dev/diag``.

    Preference order:
    1. Explicit ``device_override`` (socket, directory containing socket, or unheld node)
    2. ``qmux_gps`` Unix socket from ``qmux_paths``
    3. Unheld ``/dev/smdcntl*`` control channel node (verified via ``/proc`` holder scan)

    Returns ``(endpoint_path, is_unix_socket, state)``.
    """
    saw_perm_denied = False

    if device_override:
        try:
            st = os.lstat(device_override)
        except OSError:
            return None, False, STATE_STANDBY_NO_QMI_LOC
        if stat.S_ISDIR(st.st_mode):
            sock_path = _resolve_socket_in_dir(device_override)
            if not sock_path:
                return None, False, STATE_STANDBY_NO_QMI_LOC
            if access_fn(sock_path, os.R_OK) and access_fn(sock_path, os.W_OK):
                return sock_path, True, "QMI_LOC_READY"
            return None, False, STATE_STANDBY_QMI_LOC_PERM_DENIED
        is_sock = stat.S_ISSOCK(st.st_mode)
        if not is_sock:
            holders = find_node_holders(
                [device_override], proc_root=proc_root, self_pid=self_pid
            )
            if holders.get(device_override):
                return None, False, STATE_STANDBY_NO_QMI_LOC
        if access_fn(device_override, os.R_OK) and access_fn(device_override, os.W_OK):
            return device_override, is_sock, "QMI_LOC_READY"
        return None, False, STATE_STANDBY_QMI_LOC_PERM_DENIED

    # 1. Prefer qmux_gps Unix sockets from qmux_paths
    gps_paths = [p for p in qmux_paths if "gps" in p.lower()]
    for path in gps_paths:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        sock_path: Optional[str] = None
        if stat.S_ISSOCK(st.st_mode):
            sock_path = path
        elif stat.S_ISDIR(st.st_mode):
            sock_path = _resolve_socket_in_dir(path)
        if not sock_path:
            continue
        if access_fn(sock_path, os.R_OK) and access_fn(sock_path, os.W_OK):
            return sock_path, True, "QMI_LOC_READY"
        saw_perm_denied = True

    # 2. Fall back to an unheld /dev/smdcntl* node
    smdcntl_candidates = sorted(glob.glob(os.path.join(dev_root, "smdcntl*")))
    if smdcntl_candidates:
        holders_map = find_node_holders(
            smdcntl_candidates, proc_root=proc_root, self_pid=self_pid
        )
        for node_path in smdcntl_candidates:
            if holders_map.get(node_path):
                continue
            if access_fn(node_path, os.R_OK) and access_fn(node_path, os.W_OK):
                return node_path, False, "QMI_LOC_READY"
            saw_perm_denied = True

    if saw_perm_denied:
        return None, False, STATE_STANDBY_QMI_LOC_PERM_DENIED
    return None, False, STATE_STANDBY_NO_QMI_LOC


def open_qmi_loc_transport(
    path: str,
    is_unix_socket: bool,
    timeout: float = DEFAULT_QMI_LOC_TIMEOUT,
) -> QmuxTransport:
    """Open a ``QmuxTransport`` to a ``qmux_gps`` Unix socket or ``smdcntl`` node."""
    if is_unix_socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(path)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return QmuxTransport(sock=sock)
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    return QmuxTransport(fd=fd)


# ---------------------------------------------------------------------------
# QMI LOC client session (CTL allocate -> REG_EVENTS -> START -> STOP -> RELEASE)
# ---------------------------------------------------------------------------


class QmiLocClient(QmiClientSession):
    """QMI LOC (``0x10``) client built on ``QmiClientSession`` with clean teardown."""

    def __init__(
        self,
        transport: QmuxTransport,
        timeout: float = DEFAULT_QMI_LOC_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        super().__init__(transport=transport, timeout=timeout, stop_event=stop_event)
        self.loc_cid: Optional[int] = None
        self.session_id: Optional[int] = None
        self.started: bool = False

    def register_events(
        self,
        client_id: int,
        event_mask: int = QMI_LOC_DEFAULT_EVENT_MASK,
    ) -> Dict[str, Any]:
        """Send ``QMI_LOC_REG_EVENTS_REQ`` (``0x0021``)."""
        _, decoded = self._transact(
            service_type=QMI_SVC_LOC,
            client_id=client_id,
            msg_id=QMI_LOC_REG_EVENTS_REQ,
            tlvs={0x01: struct.pack("<Q", event_mask)},
        )
        if decoded.get("result_code") != 0:
            raise RuntimeError(
                f"QMI_LOC_REG_EVENTS_REQ failed: err={decoded.get('error_code')}"
            )
        return decoded

    def start_fixes(
        self,
        client_id: int,
        session_id: int = DEFAULT_SESSION_ID,
        fix_interval_ms: int = DEFAULT_FIX_INTERVAL_MS,
    ) -> Dict[str, Any]:
        """Send ``QMI_LOC_START_REQ`` (``0x0022``) with periodic 1 Hz fix interval."""
        tlvs = {
            0x01: struct.pack("<B", session_id & 0xFF),
            0x10: struct.pack("<I", QMI_LOC_FIX_RECURRENCE_PERIODIC),
            0x13: struct.pack("<I", max(100, int(fix_interval_ms))),
        }
        _, decoded = self._transact(
            service_type=QMI_SVC_LOC,
            client_id=client_id,
            msg_id=QMI_LOC_START_REQ,
            tlvs=tlvs,
        )
        if decoded.get("result_code") != 0:
            raise RuntimeError(
                f"QMI_LOC_START_REQ failed: err={decoded.get('error_code')}"
            )
        self.session_id = session_id & 0xFF
        self.started = True
        return decoded

    def stop_fixes(self, client_id: int, session_id: int) -> bool:
        """Send ``QMI_LOC_STOP_REQ`` (``0x0023``) cleanly during shutdown."""
        try:
            _, decoded = self._transact(
                service_type=QMI_SVC_LOC,
                client_id=client_id,
                msg_id=QMI_LOC_STOP_REQ,
                tlvs={0x01: struct.pack("<B", session_id & 0xFF)},
                allow_during_stop=True,
            )
            return decoded.get("result_code") == 0
        except (OSError, TimeoutError, ValueError):
            return False

    def start_session(
        self,
        fix_interval_ms: int = DEFAULT_FIX_INTERVAL_MS,
        session_id: int = DEFAULT_SESSION_ID,
        event_mask: int = QMI_LOC_DEFAULT_EVENT_MASK,
    ) -> int:
        """Allocate ``QMI_LOC`` CID, register events, and start periodic fixes."""
        cid = self.allocate_client_id(QMI_SVC_LOC)
        self.loc_cid = cid
        try:
            self.register_events(cid, event_mask=event_mask)
            self.start_fixes(
                cid,
                session_id=session_id,
                fix_interval_ms=fix_interval_ms,
            )
        except Exception:
            self.stop_session()
            raise
        return cid

    def stop_session(self) -> None:
        """Send ``QMI_LOC_STOP_REQ`` (if started) and release ``QMI_LOC`` CID."""
        try:
            if self.started and self.loc_cid is not None and self.session_id is not None:
                self.started = False
                self.stop_fixes(self.loc_cid, self.session_id)
        finally:
            self.release_all_client_ids()
            self.loc_cid = None

    def recv_indication(self, timeout: float = 0.5) -> Optional[Dict[str, Any]]:
        """Read one QMUX frame and decode it if it is a ``QMI_LOC`` indication."""
        raw = self.transport.recv_frame(timeout=timeout, stop_event=self.stop_event)
        return decode_qmi_loc_indication(raw)


# ---------------------------------------------------------------------------
# Self-healing QMI LOC capture loop
# ---------------------------------------------------------------------------


class SelfHealingQmiLocCapture:
    """Continuous QMI LOC GNSS capture with clean shutdown and capped backoff."""

    def __init__(
        self,
        out_dir: Path = DEFAULT_OUT_DIR,
        endpoint_finder: Optional[Callable[[], Tuple[Optional[str], bool, str]]] = None,
        transport_factory: Optional[Callable[[str, bool], QmuxTransport]] = None,
        fix_interval_ms: int = DEFAULT_FIX_INTERVAL_MS,
        session_id: int = DEFAULT_SESSION_ID,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        read_timeout_s: float = 0.5,
        qmi_timeout_s: float = DEFAULT_QMI_LOC_TIMEOUT,
        modem_audit_summary: Optional[Dict[str, Any]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.status_path = self.out_dir / DEFAULT_STATUS_PATH.name
        self.jsonl_path = self.out_dir / DEFAULT_JSONL_PATH.name
        self.events_path = self.out_dir / DEFAULT_EVENTS_PATH.name
        self.endpoint_finder = endpoint_finder or discover_qmi_loc_endpoint
        self.transport_factory = transport_factory or (
            lambda path, is_sock: open_qmi_loc_transport(
                path, is_unix_socket=is_sock, timeout=qmi_timeout_s
            )
        )
        self.fix_interval_ms = fix_interval_ms
        self.session_id = session_id
        self.initial_backoff_s = initial_backoff_s
        self.max_backoff_s = max_backoff_s
        self.read_timeout_s = read_timeout_s
        self.qmi_timeout_s = qmi_timeout_s
        self.modem_audit_summary = modem_audit_summary
        self.sleep_fn = sleep_fn

        self._stop_event = threading.Event()
        self.fix_count = 0
        self.last_state: str = STATE_STANDBY_NO_QMI_LOC
        self.backoff_history: List[float] = []

    def request_stop(self, _signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()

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

    def _sleep_interruptible(self, seconds: float) -> None:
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
        """Run the QMI LOC capture loop until duration/cycles expire or stop is requested."""
        prev_sigterm = None
        prev_sigint = None
        if install_signals:
            prev_sigterm = signal.signal(signal.SIGTERM, self.request_stop)
            prev_sigint = signal.signal(signal.SIGINT, self.request_stop)

        if duration_seconds is not None and duration_seconds > 0:
            deadline: Optional[float] = time.monotonic() + duration_seconds
        elif duration_seconds == 0:
            deadline = time.monotonic() + max(0.05, self.read_timeout_s)
        else:
            deadline = None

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

                endpoint_path, is_sock, finder_state = self.endpoint_finder()
                if not endpoint_path:
                    reason = (
                        "qmi_loc_permission_denied"
                        if finder_state == STATE_STANDBY_QMI_LOC_PERM_DENIED
                        else "no_qmi_loc_endpoint_detected"
                    )
                    last_snap = self._emit_status(
                        state=finder_state,
                        reason=reason,
                        device=None,
                        record=None,
                    )
                    if duration_seconds == 0 or (
                        max_cycles is not None and cycles >= max_cycles
                    ):
                        break
                    self._sleep_interruptible(backoff)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue

                transport: Optional[QmuxTransport] = None
                client: Optional[QmiLocClient] = None
                try:
                    transport = self.transport_factory(endpoint_path, is_sock)
                except PermissionError:
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_QMI_LOC_PERM_DENIED,
                        reason=f"permission_denied_opening_{endpoint_path}",
                        device=endpoint_path,
                    )
                    if duration_seconds == 0 or (
                        max_cycles is not None and cycles >= max_cycles
                    ):
                        break
                    self._sleep_interruptible(backoff)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue
                except OSError as exc:
                    state = (
                        STATE_STANDBY_QMI_LOC_PERM_DENIED
                        if exc.errno in (errno.EACCES, errno.EPERM)
                        else STATE_STANDBY_NO_QMI_LOC
                    )
                    last_snap = self._emit_status(
                        state=state,
                        reason=f"qmi_loc_connect_failed: {exc}",
                        device=endpoint_path,
                    )
                    if duration_seconds == 0 or (
                        max_cycles is not None and cycles >= max_cycles
                    ):
                        break
                    self._sleep_interruptible(backoff)
                    backoff = min(self.max_backoff_s, backoff * 2.0)
                    continue

                aggregator = GnssFixAggregator(device=endpoint_path)
                client = QmiLocClient(
                    transport=transport,
                    timeout=self.qmi_timeout_s,
                    stop_event=self._stop_event,
                )

                try:
                    client.start_session(
                        fix_interval_ms=self.fix_interval_ms,
                        session_id=self.session_id,
                    )
                    backoff = self.initial_backoff_s
                    self._log_event(
                        "qmi_loc_connected",
                        state=STATE_STANDBY_NO_FIX,
                        device=endpoint_path,
                    )
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_NO_FIX,
                        reason="qmi_loc_started_awaiting_fix",
                        device=endpoint_path,
                    )

                    while not self._stop_event.is_set():
                        if deadline is not None and time.monotonic() >= deadline:
                            break
                        poll_timeout = self.read_timeout_s
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            poll_timeout = min(poll_timeout, remaining)
                        try:
                            ind = client.recv_indication(timeout=poll_timeout)
                        except TimeoutError:
                            continue
                        if ind is None:
                            continue

                        proto = ind.get("protocol")
                        if proto == "QMI_LOC_GNSS_SV_INFO":
                            aggregator.feed_qmi_loc_sv_info(ind)
                        elif proto == "QMI_LOC_POSITION_REPORT":
                            rec = aggregator.feed_qmi_loc_position(ind)
                            if rec.get("fix_valid"):
                                self.fix_count += 1
                                append_jsonl(self.jsonl_path, rec)
                                last_snap = self._emit_status(
                                    state=STATE_LIVE_MODEM_QMI_LOC,
                                    reason="verified_qmi_loc_fix",
                                    device=endpoint_path,
                                    record=rec,
                                )
                            else:
                                last_snap = self._emit_status(
                                    state=STATE_STANDBY_NO_FIX,
                                    reason="qmi_loc_connected_no_fix",
                                    device=endpoint_path,
                                    record=rec,
                                )
                except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    self._log_event(
                        "qmi_loc_disconnected",
                        state=STATE_STANDBY_NO_QMI_LOC,
                        device=endpoint_path,
                        error=str(exc),
                    )
                    last_snap = self._emit_status(
                        state=STATE_STANDBY_NO_QMI_LOC,
                        reason=f"qmi_loc_disconnected: {exc}",
                        device=None,
                    )
                    if (
                        not self._stop_event.is_set()
                        and duration_seconds != 0
                        and (max_cycles is None or cycles < max_cycles)
                    ):
                        self._sleep_interruptible(backoff)
                        backoff = min(self.max_backoff_s, backoff * 2.0)
                finally:
                    try:
                        client.stop_session()
                    finally:
                        transport.close()
        finally:
            if install_signals:
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)

        return last_snap


__all__ = [
    "DEFAULT_FIX_INTERVAL_MS",
    "DEFAULT_QMI_LOC_TIMEOUT",
    "DEFAULT_SESSION_ID",
    "QMI_CTL_GET_CLIENT_ID",
    "QMI_CTL_RELEASE_CLIENT_ID",
    "QMI_LOC_DEFAULT_EVENT_MASK",
    "QMI_LOC_EVENT_GNSS_SV_INFO_IND",
    "QMI_LOC_EVENT_MASK_GNSS_SV_INFO",
    "QMI_LOC_EVENT_MASK_POSITION_REPORT",
    "QMI_LOC_EVENT_POSITION_REPORT_IND",
    "QMI_LOC_FIX_RECURRENCE_PERIODIC",
    "QMI_LOC_FIX_RECURRENCE_SINGLE",
    "QMI_LOC_REG_EVENTS_REQ",
    "QMI_LOC_SESS_STATUS_IN_PROGRESS",
    "QMI_LOC_SESS_STATUS_SUCCESS",
    "QMI_LOC_START_REQ",
    "QMI_LOC_STOP_REQ",
    "QMI_LOC_SV_INFO_STRUCT",
    "QMI_LOC_SV_INFO_VALID_SNR",
    "QMI_SVC_CTL",
    "QMI_SVC_FLAG_INDICATION",
    "QMI_SVC_LOC",
    "QmiLocClient",
    "SelfHealingQmiLocCapture",
    "decode_qmi_loc_indication",
    "decode_qmux_frame",
    "decode_tlvs",
    "discover_qmi_loc_endpoint",
    "encode_qmux_frame",
    "encode_tlv",
    "open_qmi_loc_transport",
    "parse_qmi_loc_position_ind",
    "parse_qmi_loc_sv_info_ind",
]
