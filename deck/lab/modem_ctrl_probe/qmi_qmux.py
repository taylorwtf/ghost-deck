"""Minimal Python stdlib Qualcomm QMUX / QMI framing for read-only DMS & NAS queries.

Supports:
- CTL (``0x00``):
  - ``0x0022`` ``QMI_CTL_GET_CLIENT_ID`` (allocate client ID)
  - ``0x0023`` ``QMI_CTL_RELEASE_CLIENT_ID`` (release client ID)
- DMS (``0x02``):
  - ``0x0023`` ``QMI_DMS_GET_DEVICE_REV_ID`` (device revision / firmware string)
  - ``0x002D`` ``QMI_DMS_GET_OPERATING_MODE`` (operating mode)
- NAS (``0x03``):
  - ``0x0024`` ``QMI_NAS_GET_SERVING_SYSTEM`` (serving system & radio tech)
  - ``0x0020`` ``QMI_NAS_GET_SIGNAL_STRENGTH`` (signal strength / RSRP / RSRQ)

Operating rules:
- Strictly read-only DMS and NAS queries; never issues reset, power, or NV writes.
- Every allocated QMI client ID is released in ``finally`` (including on timeout,
  transport error, ``SIGTERM``, or ``SIGINT``).
- ZERO-MOCK: Never fabricates revision strings, RF bands, or signal metrics.
"""

from __future__ import annotations

import errno
import os
import select
import socket
import struct
import tempfile
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple, Union

from . import (
    DEFAULT_QMI_TIMEOUT,
    STANDBY_NODE_ABSENT,
    STANDBY_NODE_BUSY,
    STANDBY_NO_LISTENER,
    STANDBY_PERMISSION_DENIED,
    STANDBY_UNSUPPORTED,
)

# QMUX framing constants.
QMUX_IF_TYPE = 0x01
QMUX_FLAG_CONTROL_POINT = 0x00
QMUX_FLAG_SERVICE = 0x80

# Android Qualcomm qmuxd IPC framing constants (qmuxd_msg_hdr_t, 40 bytes).
QMUXD_HDR_FMT = "<IiIIiiiiiI"
QMUXD_HDR_SIZE = struct.calcsize(QMUXD_HDR_FMT)
QMUXD_MAX_MSG_SIZE = 65536

QMUXD_MSG_WRITE_QMI_SDU = 0
QMUXD_MSG_ALLOC_QMI_CLIENT_ID = 1
QMUXD_MSG_RELEASE_QMI_CLIENT_ID = 2
QMUXD_MSG_ADD_QMUX_CLIENT = 3
QMUXD_MSG_DEL_QMUX_CLIENT = 4

QMUXD_CONN_ID_RMNET_0 = 0
QMUXD_SYS_ERR_NONE = 0
QMUXD_QMI_ERR_NONE = 0

# QMI service IDs.
QMI_SVC_CTL = 0x00
QMI_SVC_DMS = 0x02
QMI_SVC_NAS = 0x03

# QMI SDU flags.
QMI_CTL_FLAG_REQUEST = 0x00
QMI_CTL_FLAG_RESPONSE = 0x01
QMI_CTL_FLAG_INDICATION = 0x02

QMI_SVC_FLAG_REQUEST = 0x00
QMI_SVC_FLAG_RESPONSE = 0x02
QMI_SVC_FLAG_INDICATION = 0x04

# QMI message IDs (strictly read-only + CTL lifecycle).
QMI_CTL_GET_CLIENT_ID = 0x0022
QMI_CTL_RELEASE_CLIENT_ID = 0x0023

QMI_DMS_GET_DEVICE_REV_ID = 0x0023
QMI_DMS_GET_OPERATING_MODE = 0x002D

QMI_NAS_GET_SIGNAL_STRENGTH = 0x0020
QMI_NAS_GET_SERVING_SYSTEM = 0x0024

# Standard QMI Result TLV type.
QMI_TLV_RESULT = 0x02

DMS_OPERATING_MODES: Dict[int, str] = {
    0: "online",
    1: "low_power",
    2: "factory_test",
    3: "offline",
    4: "resetting",
    5: "shutting_down",
    6: "persistent_low_power",
    7: "mode_only_low_power",
}

NAS_REGISTRATION_STATES: Dict[int, str] = {
    0: "not_registered",
    1: "registered",
    2: "not_registered_searching",
    3: "registration_denied",
    4: "registration_unknown",
}

NAS_RADIO_INTERFACES: Dict[int, str] = {
    0x00: "NO_SVC",
    0x01: "CDMA_1X",
    0x02: "CDMA_1XEVDO",
    0x03: "AMPS",
    0x04: "GSM",
    0x05: "UMTS",
    0x08: "LTE",
    0x09: "TD_SCDMA",
    0x0C: "NR5G",
}


def encode_tlv(tlv_type: int, value: bytes) -> bytes:
    """Encode a single QMI TLV: ``uint8 type + uint16 LE length + value``."""
    return struct.pack("<BH", tlv_type & 0xFF, len(value)) + value


def decode_tlvs(payload: bytes) -> Dict[int, bytes]:
    """Decode QMI TLVs from ``payload`` safely (raises ``ValueError`` on truncation)."""
    tlvs: Dict[int, bytes] = {}
    offset = 0
    total = len(payload)
    while offset < total:
        if offset + 3 > total:
            raise ValueError(f"Truncated QMI TLV header at offset {offset}")
        tlv_type, tlv_len = struct.unpack_from("<BH", payload, offset)
        offset += 3
        if offset + tlv_len > total:
            raise ValueError(
                f"Truncated QMI TLV 0x{tlv_type:02X}: need {tlv_len} bytes, "
                f"have {total - offset}"
            )
        tlvs[tlv_type] = payload[offset : offset + tlv_len]
        offset += tlv_len
    return tlvs


def encode_qmi_sdu(
    service_type: int,
    txn_id: int,
    msg_id: int,
    tlvs: Optional[Dict[int, bytes]] = None,
    sdu_flags: Optional[int] = None,
) -> bytes:
    """Encode a QMI SDU (without outer QMUX or ``qmuxd`` IPC header)."""
    tlv_bytes = b""
    if tlvs:
        for tlv_type, value in tlvs.items():
            tlv_bytes += encode_tlv(tlv_type, value)

    if service_type == QMI_SVC_CTL:
        flags = QMI_CTL_FLAG_REQUEST if sdu_flags is None else sdu_flags
        sdu = struct.pack("<BBHH", flags & 0xFF, txn_id & 0xFF, msg_id & 0xFFFF, len(tlv_bytes))
    else:
        flags = QMI_SVC_FLAG_REQUEST if sdu_flags is None else sdu_flags
        sdu = struct.pack("<BHHH", flags & 0xFF, txn_id & 0xFFFF, msg_id & 0xFFFF, len(tlv_bytes))

    return sdu + tlv_bytes


def decode_qmi_sdu(service_type: int, sdu: bytes) -> Dict[str, object]:
    """Decode a QMI SDU payload into a structured dict."""
    if service_type == QMI_SVC_CTL:
        if len(sdu) < 6:
            raise ValueError(f"CTL SDU too short: {len(sdu)} bytes")
        sdu_flags, txn_id, msg_id, tlv_len = struct.unpack_from("<BBHH", sdu, 0)
        tlv_payload = sdu[6:]
    else:
        if len(sdu) < 7:
            raise ValueError(f"Service SDU too short: {len(sdu)} bytes")
        sdu_flags, txn_id, msg_id, tlv_len = struct.unpack_from("<BHHH", sdu, 0)
        tlv_payload = sdu[7:]

    if len(tlv_payload) < tlv_len:
        raise ValueError(
            f"Truncated QMI SDU TLV payload: expected {tlv_len}, got {len(tlv_payload)}"
        )

    tlvs = decode_tlvs(tlv_payload[:tlv_len])
    result_code: Optional[int] = None
    error_code: Optional[int] = None
    if QMI_TLV_RESULT in tlvs and len(tlvs[QMI_TLV_RESULT]) >= 4:
        result_code, error_code = struct.unpack_from("<HH", tlvs[QMI_TLV_RESULT], 0)

    return {
        "service_type": service_type,
        "sdu_flags": sdu_flags,
        "txn_id": txn_id,
        "msg_id": msg_id,
        "tlv_len": tlv_len,
        "tlvs": tlvs,
        "result_code": result_code,
        "error_code": error_code,
    }


def encode_qmuxd_message(
    msg_id: int,
    qmux_client_id: int = 0,
    qmux_txn_id: int = 0,
    sys_err_code: int = QMUXD_SYS_ERR_NONE,
    qmi_err_code: int = QMUXD_QMI_ERR_NONE,
    qmi_conn_id: int = QMUXD_CONN_ID_RMNET_0,
    qmi_service_id: int = 0,
    qmi_client_id: int = 0,
    control_flags: int = 0,
    payload: bytes = b"",
) -> bytes:
    """Encode an Android Qualcomm ``qmuxd_msg_hdr_t`` IPC message + optional payload."""
    total_msg_size = QMUXD_HDR_SIZE + len(payload)
    if total_msg_size > QMUXD_MAX_MSG_SIZE:
        raise ValueError(f"qmuxd IPC message too large: {total_msg_size} bytes")
    header = struct.pack(
        QMUXD_HDR_FMT,
        total_msg_size,
        int(qmux_client_id),
        int(msg_id) & 0xFFFFFFFF,
        int(qmux_txn_id) & 0xFFFFFFFF,
        int(sys_err_code),
        int(qmi_err_code),
        int(qmi_conn_id),
        int(qmi_service_id),
        int(qmi_client_id),
        int(control_flags) & 0xFFFFFFFF,
    )
    return header + payload


def decode_qmuxd_message(raw: bytes) -> Dict[str, object]:
    """Decode an Android Qualcomm ``qmuxd_msg_hdr_t`` IPC message."""
    if len(raw) < QMUXD_HDR_SIZE:
        raise ValueError(f"qmuxd IPC message too short: {len(raw)} bytes")
    (
        total_msg_size,
        qmux_client_id,
        msg_id,
        qmux_txn_id,
        sys_err_code,
        qmi_err_code,
        qmi_conn_id,
        qmi_service_id,
        qmi_client_id,
        control_flags,
    ) = struct.unpack_from(QMUXD_HDR_FMT, raw, 0)
    if total_msg_size < QMUXD_HDR_SIZE or total_msg_size > QMUXD_MAX_MSG_SIZE:
        raise ValueError(f"Invalid qmuxd total_msg_size: {total_msg_size}")
    if len(raw) < total_msg_size:
        raise ValueError(
            f"Truncated qmuxd IPC message: expected {total_msg_size} bytes, got {len(raw)}"
        )
    return {
        "total_msg_size": total_msg_size,
        "qmux_client_id": qmux_client_id,
        "msg_id": msg_id,
        "qmux_txn_id": qmux_txn_id,
        "sys_err_code": sys_err_code,
        "qmi_err_code": qmi_err_code,
        "qmi_conn_id": qmi_conn_id,
        "qmi_service_id": qmi_service_id,
        "qmi_client_id": qmi_client_id,
        "control_flags": control_flags,
        "payload": raw[QMUXD_HDR_SIZE:total_msg_size],
    }


def encode_qmux_frame(
    service_type: int,
    client_id: int,
    txn_id: int,
    msg_id: int,
    tlvs: Optional[Dict[int, bytes]] = None,
    qmux_flags: int = QMUX_FLAG_CONTROL_POINT,
    sdu_flags: Optional[int] = None,
) -> bytes:
    """Encode a complete Qualcomm QMUX + QMI SDU frame."""
    sdu = encode_qmi_sdu(
        service_type=service_type,
        txn_id=txn_id,
        msg_id=msg_id,
        tlvs=tlvs,
        sdu_flags=sdu_flags,
    )
    # QMUX length excludes the 1-byte if_type prefix.
    qmux_len = 5 + len(sdu)
    header = struct.pack(
        "<BHBBB",
        QMUX_IF_TYPE,
        qmux_len,
        qmux_flags & 0xFF,
        service_type & 0xFF,
        client_id & 0xFF,
    )
    return header + sdu


def decode_qmux_frame(frame: bytes) -> Dict[str, object]:
    """Decode a complete Qualcomm QMUX + QMI SDU frame into a structured dict."""
    if len(frame) < 12:
        raise ValueError(f"QMUX frame too short: {len(frame)} bytes")
    if_type, qmux_len, qmux_flags, service_type, client_id = struct.unpack_from("<BHBBB", frame, 0)
    if if_type != QMUX_IF_TYPE:
        raise ValueError(f"Invalid QMUX if_type: 0x{if_type:02X}")
    expected_total = 1 + qmux_len
    if len(frame) < expected_total:
        raise ValueError(
            f"Truncated QMUX frame: expected {expected_total} bytes, got {len(frame)}"
        )

    sdu_decoded = decode_qmi_sdu(service_type, frame[6:expected_total])
    return {
        "if_type": if_type,
        "length": qmux_len,
        "qmux_flags": qmux_flags,
        "service_type": service_type,
        "client_id": client_id,
        "sdu_flags": sdu_decoded["sdu_flags"],
        "txn_id": sdu_decoded["txn_id"],
        "msg_id": sdu_decoded["msg_id"],
        "tlv_len": sdu_decoded["tlv_len"],
        "tlvs": sdu_decoded["tlvs"],
        "result_code": sdu_decoded["result_code"],
        "error_code": sdu_decoded["error_code"],
    }


def parse_dms_device_rev(decoded: Dict[str, object]) -> Dict[str, object]:
    """Parse ``QMI_DMS_GET_DEVICE_REV_ID`` (``0x0023``) response."""
    tlvs: Dict[int, bytes] = decoded["tlvs"]  # type: ignore[assignment]
    ok = decoded.get("result_code") == 0
    rev = ""
    if ok and 0x01 in tlvs:
        rev = tlvs[0x01].rstrip(b"\x00").decode("utf-8", "replace").strip()
    return {
        "ok": ok and bool(rev),
        "device_rev_id": rev or None,
        "msm8953_present": "MSM8953" in rev.upper() if rev else False,
        "mpss_present": "MPSS" in rev.upper() if rev else False,
        "error_code": decoded.get("error_code"),
    }


def parse_dms_operating_mode(decoded: Dict[str, object]) -> Dict[str, object]:
    """Parse ``QMI_DMS_GET_OPERATING_MODE`` (``0x002D``) response."""
    tlvs: Dict[int, bytes] = decoded["tlvs"]  # type: ignore[assignment]
    ok = decoded.get("result_code") == 0
    mode_id: Optional[int] = None
    mode_name: Optional[str] = None
    if ok and 0x01 in tlvs and len(tlvs[0x01]) >= 1:
        mode_id = tlvs[0x01][0]
        mode_name = DMS_OPERATING_MODES.get(mode_id, f"unknown_{mode_id}")
    return {
        "ok": ok and mode_id is not None,
        "operating_mode_id": mode_id,
        "operating_mode": mode_name,
        "error_code": decoded.get("error_code"),
    }


def parse_nas_serving_system(decoded: Dict[str, object]) -> Dict[str, object]:
    """Parse ``QMI_NAS_GET_SERVING_SYSTEM`` (``0x0024``) response."""
    tlvs: Dict[int, bytes] = decoded["tlvs"]  # type: ignore[assignment]
    ok = decoded.get("result_code") == 0
    reg_state: Optional[str] = None
    radio_interfaces: List[str] = []
    mcc: Optional[int] = None
    mnc: Optional[int] = None

    if ok and 0x01 in tlvs and len(tlvs[0x01]) >= 5:
        raw = tlvs[0x01]
        reg_id = raw[0]
        reg_state = NAS_REGISTRATION_STATES.get(reg_id, f"unknown_{reg_id}")
        count = raw[4]
        for idx in range(min(count, len(raw) - 5)):
            rat_code = raw[5 + idx]
            radio_interfaces.append(NAS_RADIO_INTERFACES.get(rat_code, f"RAT_0x{rat_code:02X}"))

    if ok and 0x12 in tlvs and len(tlvs[0x12]) >= 4:
        mcc, mnc = struct.unpack_from("<HH", tlvs[0x12], 0)

    return {
        "ok": ok and reg_state is not None,
        "registration_state": reg_state,
        "radio_interfaces": radio_interfaces,
        "mcc": mcc,
        "mnc": mnc,
        "error_code": decoded.get("error_code"),
    }


def parse_nas_signal_strength(decoded: Dict[str, object]) -> Dict[str, object]:
    """Parse ``QMI_NAS_GET_SIGNAL_STRENGTH`` (``0x0020``) response."""
    tlvs: Dict[int, bytes] = decoded["tlvs"]  # type: ignore[assignment]
    ok = decoded.get("result_code") == 0
    rssi_dbm: Optional[int] = None
    radio_interface: Optional[str] = None
    rsrq_db: Optional[int] = None
    rsrp_dbm: Optional[int] = None

    if ok and 0x01 in tlvs and len(tlvs[0x01]) >= 2:
        sig_val, rat_code = struct.unpack_from("<bB", tlvs[0x01], 0)
        rssi_dbm = sig_val
        radio_interface = NAS_RADIO_INTERFACES.get(rat_code, f"RAT_0x{rat_code:02X}")

    # Per Qualcomm QMI NAS 0x0020: TLV 0x14 is 1-byte EV-DO SINR; LTE RSRQ is TLV 0x16 (<bB).
    if ok and 0x16 in tlvs and len(tlvs[0x16]) >= 2:
        rsrq_val, _ = struct.unpack_from("<bB", tlvs[0x16], 0)
        rsrq_db = rsrq_val

    if ok and 0x18 in tlvs and len(tlvs[0x18]) >= 2:
        (rsrp_val,) = struct.unpack_from("<h", tlvs[0x18], 0)
        rsrp_dbm = rsrp_val

    return {
        "ok": ok and (rssi_dbm is not None or rsrp_dbm is not None or rsrq_db is not None),
        "rssi_dbm": rssi_dbm,
        "radio_interface": radio_interface,
        "rsrq_db": rsrq_db,
        "rsrp_dbm": rsrp_dbm,
        "error_code": decoded.get("error_code"),
    }


class QmuxTransport:
    """Minimal non-blocking ``select``-bounded raw QMUX transport over an fd or socket."""

    protocol_name = "QMI_QMUX"

    def __init__(
        self,
        fd: Optional[int] = None,
        sock: Optional[socket.socket] = None,
        owns_handle: bool = True,
    ) -> None:
        if fd is None and sock is None:
            raise ValueError("Either fd or sock must be provided")
        self._fd = fd
        self._sock = sock
        self._owns_handle = owns_handle
        self._closed = False
        self._rx_buf = bytearray()

    def fileno(self) -> int:
        if self._sock is not None:
            return self._sock.fileno()
        assert self._fd is not None
        return self._fd

    def send_frame(
        self,
        frame: bytes,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        view = memoryview(frame)
        sent = 0
        fn = self.fileno()
        while sent < len(frame):
            if stop_event is not None and stop_event.is_set():
                raise TimeoutError("Stopped before QMUX send completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out writing QMUX frame")
            _, writable, _ = select.select([], [fn], [], min(0.15, remaining))
            if not writable:
                continue
            try:
                if self._sock is not None:
                    n = self._sock.send(view[sent:])
                else:
                    n = os.write(fn, view[sent:])
                if n <= 0:
                    raise OSError(errno.EPIPE, "QMUX transport closed during send")
                sent += n
            except BlockingIOError:
                continue

    def recv_frame(
        self,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> bytes:
        """Read one complete QMUX frame bounded by ``timeout``."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        fn = self.fileno()
        expected_total: Optional[int] = None

        while True:
            if expected_total is None and len(self._rx_buf) >= 3:
                if_type, qmux_len = struct.unpack_from("<BH", self._rx_buf, 0)
                if if_type != QMUX_IF_TYPE or qmux_len < 5:
                    self._rx_buf.clear()
                    raise ValueError(
                        f"Malformed QMUX prefix: if_type=0x{if_type:02X}, len={qmux_len}"
                    )
                expected_total = 1 + qmux_len
            if expected_total is not None and len(self._rx_buf) >= expected_total:
                frame = bytes(self._rx_buf[:expected_total])
                del self._rx_buf[:expected_total]
                return frame

            if stop_event is not None and stop_event.is_set():
                raise TimeoutError("Stopped before QMUX recv completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading QMUX frame")
            readable, _, _ = select.select([fn], [], [], min(0.15, remaining))
            if not readable:
                continue
            need = 4096 if expected_total is None else max(1, expected_total - len(self._rx_buf))
            try:
                if self._sock is not None:
                    chunk = self._sock.recv(need)
                else:
                    chunk = os.read(fn, need)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not chunk:
                raise OSError(errno.ECONNRESET, "QMUX peer closed connection")
            self._rx_buf.extend(chunk)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._owns_handle:
            return
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        elif self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass


class QmuxdIpcTransport:
    """Stdlib-only Android ``qmuxd`` IPC transport over ``AF_UNIX`` ``SOCK_STREAM``."""

    protocol_name = "QMI_QMUXD_IPC"

    def __init__(
        self,
        sock: socket.socket,
        client_sock_path: Optional[str] = None,
        qmux_client_id: Optional[int] = None,
        qmi_conn_id: int = QMUXD_CONN_ID_RMNET_0,
        owns_handle: bool = True,
    ) -> None:
        self._sock = sock
        self._client_sock_path = client_sock_path
        self.qmux_client_id = (
            (os.getpid() & 0x7FFFFFFF) if qmux_client_id is None else int(qmux_client_id)
        )
        self.qmi_conn_id = int(qmi_conn_id)
        self._owns_handle = owns_handle
        self._closed = False
        self._registered = False
        self._rx_buf = bytearray()
        self._qmux_txn = 0

    @property
    def client_sock_path(self) -> Optional[str]:
        return self._client_sock_path

    def fileno(self) -> int:
        return self._sock.fileno()

    def next_qmux_txn_id(self) -> int:
        self._qmux_txn = (self._qmux_txn % 0x7FFFFFFF) + 1
        return self._qmux_txn

    @classmethod
    def connect(
        cls,
        server_path: str,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
        qmi_conn_id: int = QMUXD_CONN_ID_RMNET_0,
        client_socket_dir: Optional[str] = None,
    ) -> "QmuxdIpcTransport":
        """Bind a temporary local Unix client socket, connect to ``qmuxd``, and register."""
        if stop_event is not None and stop_event.is_set():
            raise TimeoutError("Stopped before qmuxd IPC connect")

        sock_dir = client_socket_dir or tempfile.gettempdir()
        client_sock_path = os.path.join(
            sock_dir, f"qmuxc_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        )
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        transport: Optional[QmuxdIpcTransport] = None
        try:
            sock.bind(client_sock_path)
            sock.settimeout(max(0.05, float(timeout)))
            sock.connect(server_path)
            sock.setblocking(False)
            transport = cls(
                sock=sock,
                client_sock_path=client_sock_path,
                qmi_conn_id=qmi_conn_id,
                owns_handle=True,
            )
            transport.register_client(timeout=timeout, stop_event=stop_event)
            return transport
        except BaseException:
            if transport is not None:
                transport.close()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
                try:
                    os.unlink(client_sock_path)
                except OSError:
                    pass
            raise

    def send_message(
        self,
        message: bytes,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        view = memoryview(message)
        sent = 0
        fn = self.fileno()
        while sent < len(message):
            if stop_event is not None and stop_event.is_set():
                raise TimeoutError("Stopped before qmuxd IPC send completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out writing qmuxd IPC message")
            _, writable, _ = select.select([], [fn], [], min(0.15, remaining))
            if not writable:
                continue
            try:
                n = self._sock.send(view[sent:])
                if n <= 0:
                    raise OSError(errno.EPIPE, "qmuxd IPC transport closed during send")
                sent += n
            except BlockingIOError:
                continue

    def recv_message(
        self,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> bytes:
        """Read one complete ``qmuxd_msg_hdr_t`` IPC message bounded by ``timeout``."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        fn = self.fileno()
        expected_total: Optional[int] = None

        while True:
            if expected_total is None and len(self._rx_buf) >= 4:
                (total_msg_size,) = struct.unpack_from("<I", self._rx_buf, 0)
                if total_msg_size < QMUXD_HDR_SIZE or total_msg_size > QMUXD_MAX_MSG_SIZE:
                    self._rx_buf.clear()
                    raise ValueError(f"Malformed qmuxd total_msg_size: {total_msg_size}")
                expected_total = total_msg_size
            if expected_total is not None and len(self._rx_buf) >= expected_total:
                msg = bytes(self._rx_buf[:expected_total])
                del self._rx_buf[:expected_total]
                return msg

            if stop_event is not None and stop_event.is_set():
                raise TimeoutError("Stopped before qmuxd IPC recv completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading qmuxd IPC message")
            readable, _, _ = select.select([fn], [], [], min(0.15, remaining))
            if not readable:
                continue
            need = 4096 if expected_total is None else max(1, expected_total - len(self._rx_buf))
            try:
                chunk = self._sock.recv(need)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not chunk:
                raise OSError(errno.ECONNRESET, "qmuxd peer closed connection")
            self._rx_buf.extend(chunk)

    def register_client(
        self,
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> int:
        """Register this client socket with ``qmuxd`` via ``QMUXD_MSG_ADD_QMUX_CLIENT``."""
        txn_id = self.next_qmux_txn_id()
        req = encode_qmuxd_message(
            msg_id=QMUXD_MSG_ADD_QMUX_CLIENT,
            qmux_client_id=self.qmux_client_id,
            qmux_txn_id=txn_id,
            qmi_conn_id=self.qmi_conn_id,
        )
        self.send_message(req, timeout=timeout, stop_event=stop_event)

        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for qmuxd client registration")
            raw = self.recv_message(timeout=remaining, stop_event=stop_event)
            decoded = decode_qmuxd_message(raw)
            if (
                decoded["msg_id"] == QMUXD_MSG_ADD_QMUX_CLIENT
                and decoded["qmux_txn_id"] == txn_id
            ):
                if (
                    decoded["sys_err_code"] != QMUXD_SYS_ERR_NONE
                    or decoded["qmi_err_code"] != QMUXD_QMI_ERR_NONE
                ):
                    raise RuntimeError(
                        f"qmuxd client registration failed: sys_err={decoded['sys_err_code']} "
                        f"qmi_err={decoded['qmi_err_code']}"
                    )
                assigned = int(decoded["qmux_client_id"])  # type: ignore[arg-type]
                if assigned >= 0:
                    self.qmux_client_id = assigned
                self._registered = True
                return self.qmux_client_id

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._registered:
                try:
                    del_msg = encode_qmuxd_message(
                        msg_id=QMUXD_MSG_DEL_QMUX_CLIENT,
                        qmux_client_id=self.qmux_client_id,
                        qmux_txn_id=self.next_qmux_txn_id(),
                        qmi_conn_id=self.qmi_conn_id,
                    )
                    self.send_message(del_msg, timeout=0.15, stop_event=None)
                except (OSError, TimeoutError, ValueError):
                    pass
                self._registered = False
        finally:
            if self._owns_handle:
                try:
                    self._sock.close()
                except OSError:
                    pass
            if self._client_sock_path:
                try:
                    os.unlink(self._client_sock_path)
                except OSError:
                    pass


class QmiClientSession:
    """Manages read-only QMI CTL/DMS/NAS transactions with guaranteed CID release.

    Supports both raw QMUX (``QmuxTransport``) and Android ``qmuxd`` IPC
    (``QmuxdIpcTransport``).
    """

    def __init__(
        self,
        transport: Union[QmuxTransport, QmuxdIpcTransport],
        timeout: float = DEFAULT_QMI_TIMEOUT,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self.transport = transport
        self.timeout = timeout
        self.stop_event = stop_event
        self._ctl_txn = 0
        self._svc_txn = 0
        self.allocated_cids: List[Tuple[int, int]] = []
        self.released_cids: List[Tuple[int, int]] = []

    def _next_ctl_txn(self) -> int:
        self._ctl_txn = (self._ctl_txn % 255) + 1
        return self._ctl_txn

    def _next_svc_txn(self) -> int:
        self._svc_txn = (self._svc_txn % 65535) + 1
        return self._svc_txn

    def _transact(
        self,
        service_type: int,
        client_id: int,
        msg_id: int,
        tlvs: Optional[Dict[int, bytes]] = None,
        allow_during_stop: bool = False,
    ) -> Tuple[bytes, Dict[str, object]]:
        txn_id = self._next_ctl_txn() if service_type == QMI_SVC_CTL else self._next_svc_txn()
        expected_sdu_flags = (
            QMI_CTL_FLAG_RESPONSE if service_type == QMI_SVC_CTL else QMI_SVC_FLAG_RESPONSE
        )
        effective_stop = None if allow_during_stop else self.stop_event

        if isinstance(self.transport, QmuxdIpcTransport):
            sdu = encode_qmi_sdu(
                service_type=service_type,
                txn_id=txn_id,
                msg_id=msg_id,
                tlvs=tlvs,
            )
            qmux_txn_id = self.transport.next_qmux_txn_id()
            req = encode_qmuxd_message(
                msg_id=QMUXD_MSG_WRITE_QMI_SDU,
                qmux_client_id=self.transport.qmux_client_id,
                qmux_txn_id=qmux_txn_id,
                qmi_conn_id=self.transport.qmi_conn_id,
                qmi_service_id=service_type,
                qmi_client_id=client_id,
                payload=sdu,
            )
            self.transport.send_message(req, timeout=self.timeout, stop_event=effective_stop)

            deadline = time.monotonic() + max(0.05, float(self.timeout))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for qmuxd QMI response svc=0x{service_type:02X} "
                        f"msg=0x{msg_id:04X}"
                    )
                raw = self.transport.recv_message(timeout=remaining, stop_event=effective_stop)
                ipc_msg = decode_qmuxd_message(raw)
                if ipc_msg["msg_id"] != QMUXD_MSG_WRITE_QMI_SDU:
                    continue
                if (
                    ipc_msg["qmi_service_id"] != service_type
                    or ipc_msg["qmi_client_id"] != client_id
                ):
                    continue
                if ipc_msg["sys_err_code"] != QMUXD_SYS_ERR_NONE:
                    if ipc_msg["qmux_txn_id"] == qmux_txn_id:
                        raise RuntimeError(
                            f"qmuxd SDU error svc=0x{service_type:02X} msg=0x{msg_id:04X}: "
                            f"sys_err={ipc_msg['sys_err_code']} qmi_err={ipc_msg['qmi_err_code']}"
                        )
                    continue
                payload = ipc_msg["payload"]
                assert isinstance(payload, bytes)
                decoded = decode_qmi_sdu(service_type, payload)
                decoded["client_id"] = ipc_msg["qmi_client_id"]
                if (
                    decoded["service_type"] == service_type
                    and decoded["client_id"] == client_id
                    and decoded["sdu_flags"] == expected_sdu_flags
                    and decoded["txn_id"] == txn_id
                    and decoded["msg_id"] == msg_id
                ):
                    return raw, decoded

        req = encode_qmux_frame(
            service_type=service_type,
            client_id=client_id,
            txn_id=txn_id,
            msg_id=msg_id,
            tlvs=tlvs,
        )
        self.transport.send_frame(req, timeout=self.timeout, stop_event=effective_stop)

        deadline = time.monotonic() + max(0.05, float(self.timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for QMI response svc=0x{service_type:02X} "
                    f"msg=0x{msg_id:04X}"
                )
            raw = self.transport.recv_frame(timeout=remaining, stop_event=effective_stop)
            decoded = decode_qmux_frame(raw)
            # Ignore unsolicited indications and frames for other clients while waiting.
            if (
                decoded["service_type"] == service_type
                and decoded["client_id"] == client_id
                and decoded["sdu_flags"] == expected_sdu_flags
                and decoded["txn_id"] == txn_id
                and decoded["msg_id"] == msg_id
            ):
                return raw, decoded

    def allocate_client_id(self, service_type: int) -> int:
        """Allocate a QMI client ID via ``qmuxd`` IPC or ``QMI_CTL_GET_CLIENT_ID``."""
        if isinstance(self.transport, QmuxdIpcTransport):
            qmux_txn_id = self.transport.next_qmux_txn_id()
            req = encode_qmuxd_message(
                msg_id=QMUXD_MSG_ALLOC_QMI_CLIENT_ID,
                qmux_client_id=self.transport.qmux_client_id,
                qmux_txn_id=qmux_txn_id,
                qmi_conn_id=self.transport.qmi_conn_id,
                qmi_service_id=service_type,
                qmi_client_id=0,
            )
            self.transport.send_message(req, timeout=self.timeout, stop_event=self.stop_event)

            deadline = time.monotonic() + max(0.05, float(self.timeout))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for qmuxd CID allocation svc=0x{service_type:02X}"
                    )
                raw = self.transport.recv_message(timeout=remaining, stop_event=self.stop_event)
                ipc_msg = decode_qmuxd_message(raw)
                if (
                    ipc_msg["msg_id"] != QMUXD_MSG_ALLOC_QMI_CLIENT_ID
                    or ipc_msg["qmux_txn_id"] != qmux_txn_id
                ):
                    continue
                if (
                    ipc_msg["sys_err_code"] != QMUXD_SYS_ERR_NONE
                    or ipc_msg["qmi_err_code"] != QMUXD_QMI_ERR_NONE
                ):
                    raise RuntimeError(
                        f"qmuxd allocate client ID failed for svc=0x{service_type:02X}: "
                        f"sys_err={ipc_msg['sys_err_code']} qmi_err={ipc_msg['qmi_err_code']}"
                    )
                resp_svc = int(ipc_msg["qmi_service_id"])  # type: ignore[arg-type]
                cid = int(ipc_msg["qmi_client_id"])  # type: ignore[arg-type]
                if resp_svc != service_type:
                    raise ValueError(
                        f"qmuxd allocate service mismatch: expected 0x{service_type:02X}, "
                        f"got 0x{resp_svc:02X}"
                    )
                if cid < 0 or cid > 0xFF:
                    raise ValueError(f"qmuxd allocate returned invalid client_id: {cid}")
                self.allocated_cids.append((service_type, cid))
                return cid

        _, decoded = self._transact(
            service_type=QMI_SVC_CTL,
            client_id=0x00,
            msg_id=QMI_CTL_GET_CLIENT_ID,
            tlvs={0x01: struct.pack("<B", service_type & 0xFF)},
        )
        if decoded.get("result_code") != 0:
            raise RuntimeError(
                f"CTL allocate client ID failed for svc=0x{service_type:02X}: "
                f"err={decoded.get('error_code')}"
            )
        tlvs: Dict[int, bytes] = decoded["tlvs"]  # type: ignore[assignment]
        if 0x01 not in tlvs or len(tlvs[0x01]) < 2:
            raise ValueError("CTL allocate response missing TLV 0x01")
        resp_svc, cid = struct.unpack_from("<BB", tlvs[0x01], 0)
        if resp_svc != service_type:
            raise ValueError(
                f"CTL allocate service mismatch: expected 0x{service_type:02X}, got 0x{resp_svc:02X}"
            )
        self.allocated_cids.append((service_type, cid))
        return cid

    def release_client_id(self, service_type: int, client_id: int) -> bool:
        """Release a QMI client ID via ``qmuxd`` IPC or ``QMI_CTL_RELEASE_CLIENT_ID``."""
        if isinstance(self.transport, QmuxdIpcTransport):
            try:
                qmux_txn_id = self.transport.next_qmux_txn_id()
                req = encode_qmuxd_message(
                    msg_id=QMUXD_MSG_RELEASE_QMI_CLIENT_ID,
                    qmux_client_id=self.transport.qmux_client_id,
                    qmux_txn_id=qmux_txn_id,
                    qmi_conn_id=self.transport.qmi_conn_id,
                    qmi_service_id=service_type,
                    qmi_client_id=client_id,
                )
                self.transport.send_message(req, timeout=self.timeout, stop_event=None)

                deadline = time.monotonic() + max(0.05, float(self.timeout))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    raw = self.transport.recv_message(timeout=remaining, stop_event=None)
                    ipc_msg = decode_qmuxd_message(raw)
                    if (
                        ipc_msg["msg_id"] == QMUXD_MSG_RELEASE_QMI_CLIENT_ID
                        and ipc_msg["qmux_txn_id"] == qmux_txn_id
                    ):
                        ok = (
                            ipc_msg["sys_err_code"] == QMUXD_SYS_ERR_NONE
                            and ipc_msg["qmi_err_code"] == QMUXD_QMI_ERR_NONE
                        )
                        if ok:
                            self.released_cids.append((service_type, client_id))
                        return ok
            except (OSError, TimeoutError, ValueError):
                return False

        try:
            _, decoded = self._transact(
                service_type=QMI_SVC_CTL,
                client_id=0x00,
                msg_id=QMI_CTL_RELEASE_CLIENT_ID,
                tlvs={0x01: struct.pack("<BB", service_type & 0xFF, client_id & 0xFF)},
                allow_during_stop=True,
            )
            ok = decoded.get("result_code") == 0
            if ok:
                self.released_cids.append((service_type, client_id))
            return ok
        except (OSError, TimeoutError, ValueError):
            return False

    def release_all_client_ids(self) -> List[Dict[str, int]]:
        """Release every allocated client ID that has not yet been released."""
        pending = list(self.allocated_cids)
        self.allocated_cids.clear()
        for svc, cid in pending:
            if (svc, cid) not in self.released_cids:
                self.release_client_id(svc, cid)
        return [{"service_type": svc, "client_id": cid} for svc, cid in self.released_cids]

    def query_dms_device_rev(self, client_id: int) -> Tuple[str, Dict[str, object]]:
        raw, decoded = self._transact(QMI_SVC_DMS, client_id, QMI_DMS_GET_DEVICE_REV_ID)
        return raw.hex()[:256], parse_dms_device_rev(decoded)

    def query_dms_operating_mode(self, client_id: int) -> Tuple[str, Dict[str, object]]:
        raw, decoded = self._transact(QMI_SVC_DMS, client_id, QMI_DMS_GET_OPERATING_MODE)
        return raw.hex()[:256], parse_dms_operating_mode(decoded)

    def query_nas_serving_system(self, client_id: int) -> Tuple[str, Dict[str, object]]:
        raw, decoded = self._transact(QMI_SVC_NAS, client_id, QMI_NAS_GET_SERVING_SYSTEM)
        return raw.hex()[:256], parse_nas_serving_system(decoded)

    def query_nas_signal_strength(self, client_id: int) -> Tuple[str, Dict[str, object]]:
        # Optional TLV 0x10 request mask (uint16 LE) requests RSSI/RSRQ/RSRP read-only.
        raw, decoded = self._transact(
            QMI_SVC_NAS,
            client_id,
            QMI_NAS_GET_SIGNAL_STRENGTH,
            tlvs={0x10: struct.pack("<H", 0x00FF)},
        )
        return raw.hex()[:256], parse_nas_signal_strength(decoded)


def _errno_to_standby(err: int) -> str:
    if err in (errno.EACCES, errno.EPERM):
        return STANDBY_PERMISSION_DENIED
    if err in (errno.ENOENT, errno.ENXIO, errno.ENODEV):
        return STANDBY_NODE_ABSENT
    if err == errno.ECONNREFUSED:
        return STANDBY_NO_LISTENER
    if err == errno.EBUSY:
        return STANDBY_NODE_BUSY
    return STANDBY_UNSUPPORTED


def _empty_qmi_result(
    path: str,
    protocol: str,
    status: str,
    errors: List[str],
) -> Dict[str, object]:
    return {
        "path": path,
        "protocol": protocol,
        "status": status,
        "raw_excerpts": {},
        "parsed_telemetry": {
            "verified": False,
            "dms_device_rev": None,
            "dms_operating_mode": None,
            "nas_serving_system": None,
            "nas_signal_strength": None,
        },
        "errors": errors,
        "client_ids_released": [],
    }


def probe_qmi_transport(
    transport: Union[QmuxTransport, QmuxdIpcTransport],
    timeout: float = DEFAULT_QMI_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """Run read-only DMS + NAS QMI queries over ``transport``, always releasing CIDs."""
    session = QmiClientSession(transport, timeout=timeout, stop_event=stop_event)
    raw_excerpts: Dict[str, str] = {}
    dms_rev: Optional[Dict[str, object]] = None
    dms_opmode: Optional[Dict[str, object]] = None
    nas_serving: Optional[Dict[str, object]] = None
    nas_signal: Optional[Dict[str, object]] = None
    errors: List[str] = []

    try:
        # 1. Read-only DMS queries (0x02).
        if stop_event is None or not stop_event.is_set():
            try:
                dms_cid = session.allocate_client_id(QMI_SVC_DMS)
                try:
                    raw_hex, dms_rev = session.query_dms_device_rev(dms_cid)
                    raw_excerpts["dms_device_rev"] = raw_hex
                except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    errors.append(f"dms_device_rev: {exc}")
                if stop_event is None or not stop_event.is_set():
                    try:
                        raw_hex, dms_opmode = session.query_dms_operating_mode(dms_cid)
                        raw_excerpts["dms_operating_mode"] = raw_hex
                    except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                        errors.append(f"dms_operating_mode: {exc}")
            except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                errors.append(f"dms_allocate: {exc}")

        # 2. Read-only NAS queries (0x03).
        if stop_event is None or not stop_event.is_set():
            try:
                nas_cid = session.allocate_client_id(QMI_SVC_NAS)
                try:
                    raw_hex, nas_serving = session.query_nas_serving_system(nas_cid)
                    raw_excerpts["nas_serving_system"] = raw_hex
                except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    errors.append(f"nas_serving_system: {exc}")
                if stop_event is None or not stop_event.is_set():
                    try:
                        raw_hex, nas_signal = session.query_nas_signal_strength(nas_cid)
                        raw_excerpts["nas_signal_strength"] = raw_hex
                    except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                        errors.append(f"nas_signal_strength: {exc}")
            except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                errors.append(f"nas_allocate: {exc}")
    finally:
        released = session.release_all_client_ids()
        transport.close()

    verified = bool(
        (dms_rev and dms_rev.get("ok"))
        or (dms_opmode and dms_opmode.get("ok"))
        or (nas_serving and nas_serving.get("ok"))
        or (nas_signal and nas_signal.get("ok"))
    )

    return {
        "protocol": getattr(transport, "protocol_name", "QMI_QMUX"),
        "status": "VERIFIED" if verified else STANDBY_UNSUPPORTED,
        "raw_excerpts": raw_excerpts,
        "parsed_telemetry": {
            "verified": verified,
            "dms_device_rev": dms_rev,
            "dms_operating_mode": dms_opmode,
            "nas_serving_system": nas_serving,
            "nas_signal_strength": nas_signal,
        },
        "errors": errors,
        "client_ids_released": released,
    }


def probe_qmi_smdcntl_endpoint(
    path: str,
    timeout: float = DEFAULT_QMI_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """Open an uncontested ``/dev/smdcntl*`` char device and run raw QMUX queries."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        transport = QmuxTransport(fd=fd)
    except OSError as exc:
        standby = _errno_to_standby(exc.errno or errno.EIO)
        return _empty_qmi_result(path, "QMI_QMUX", standby, [exc.strerror or str(exc)])

    result = probe_qmi_transport(transport, timeout=timeout, stop_event=stop_event)
    result["path"] = path
    return result


def probe_qmuxd_socket_endpoint(
    path: str,
    timeout: float = DEFAULT_QMI_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
    client_socket_dir: Optional[str] = None,
) -> Dict[str, object]:
    """Connect to an Android ``qmuxd`` Unix socket using ``qmuxd_msg_hdr_t`` IPC framing."""
    try:
        transport = QmuxdIpcTransport.connect(
            server_path=path,
            timeout=timeout,
            stop_event=stop_event,
            client_socket_dir=client_socket_dir,
        )
    except TimeoutError as exc:
        return _empty_qmi_result(path, "QMI_QMUXD_IPC", STANDBY_UNSUPPORTED, [str(exc)])
    except OSError as exc:
        standby = _errno_to_standby(exc.errno or errno.EIO)
        return _empty_qmi_result(path, "QMI_QMUXD_IPC", standby, [exc.strerror or str(exc)])
    except (ValueError, RuntimeError) as exc:
        return _empty_qmi_result(path, "QMI_QMUXD_IPC", STANDBY_UNSUPPORTED, [str(exc)])

    result = probe_qmi_transport(transport, timeout=timeout, stop_event=stop_event)
    result["path"] = path
    return result


def probe_qmi_endpoint(
    path: str,
    is_unix_socket: bool = False,
    timeout: float = DEFAULT_QMI_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """Dispatch QMI probing to ``qmuxd`` IPC (Unix socket) or raw QMUX (char device)."""
    if is_unix_socket:
        return probe_qmuxd_socket_endpoint(path=path, timeout=timeout, stop_event=stop_event)
    return probe_qmi_smdcntl_endpoint(path=path, timeout=timeout, stop_event=stop_event)
