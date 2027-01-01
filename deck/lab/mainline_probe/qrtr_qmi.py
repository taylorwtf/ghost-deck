"""Pure-Python stdlib ``AF_QIPCRTR`` QMI-NAS client for mainline MSM8953.

Communicates directly with the Linux kernel QRTR router (address family ``42``)
and the modem's QMI Network Access Service (NAS, service ID ``0x03``) using
only Python 3 standard library modules (``socket``, ``struct``, ``select``).

Supported read-only QMI-NAS queries:
- ``0x0024`` ``QMI_NAS_GET_SERVING_SYSTEM`` (registration, RAT, TAC, cell ID)
- ``0x0043`` ``QMI_NAS_GET_CELL_LOCATION_INFO`` (LTE PCI, EARFCN, TAC, cell ID)
- ``0x004F`` ``QMI_NAS_GET_SIGNAL_INFO`` (LTE RSSI, RSRQ, RSRP, SNR)
- ``0x0031`` ``QMI_NAS_GET_RF_BAND_INFO`` (optional active LTE band class)

Guardrails:
- OFFLINE-FIRST: Python 3 stdlib only; zero third-party packages or network calls.
- ZERO-MOCK: Never fabricates TLV responses or serving-cell metrics. Returns
  ``STANDBY`` when ``AF_QIPCRTR`` is unsupported or no NAS server advertises.
- BOUNDED I/O: Strict monotonic deadlines, packet caps, and byte limits so a
  stalled modem cannot hang ``mainline_probe`` or hold ``LabInstanceLock``.
"""

from __future__ import annotations

import errno
import select
import socket
import struct
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import STATUS_OK, STATUS_STANDBY

# Linux UAPI <linux/qrtr.h> constants
AF_QIPCRTR: int = getattr(socket, "AF_QIPCRTR", 42)
QRTR_NODE_BCAST: int = 0xFFFFFFFF
QRTR_PORT_CTRL: int = 0xFFFFFFFE

QRTR_TYPE_DATA: int = 1
QRTR_TYPE_HELLO: int = 2
QRTR_TYPE_BYE: int = 3
QRTR_TYPE_NEW_SERVER: int = 4
QRTR_TYPE_DEL_SERVER: int = 5
QRTR_TYPE_DEL_CLIENT: int = 6
QRTR_TYPE_RESUME_TX: int = 7
QRTR_TYPE_EXIT: int = 8
QRTR_TYPE_PING: int = 9
QRTR_TYPE_NEW_LOOKUP: int = 10
QRTR_TYPE_DEL_LOOKUP: int = 11

# QMI service and SDU framing constants (headerless over QRTR)
QMI_SVC_NAS: int = 0x03

QMI_SDU_FLAG_REQUEST: int = 0x00
QMI_SDU_FLAG_RESPONSE: int = 0x02
QMI_SDU_FLAG_INDICATION: int = 0x04

# Read-only QMI-NAS message IDs
QMI_NAS_GET_SERVING_SYSTEM: int = 0x0024
QMI_NAS_GET_RF_BAND_INFO: int = 0x0031
QMI_NAS_GET_CELL_LOCATION_INFO: int = 0x0043
QMI_NAS_GET_SIGNAL_INFO: int = 0x004F

# Standard QMI Result TLV
QMI_TLV_RESULT: int = 0x02

# Bounded I/O defaults
DEFAULT_QRTR_TIMEOUT_S: float = 2.0
DEFAULT_MAX_QRTR_PACKETS: int = 64
DEFAULT_MAX_QRTR_PACKET_BYTES: int = 8192

# Standby reason codes for native QRTR collector
STANDBY_QRTR_UNSUPPORTED: str = "STANDBY_QRTR_UNSUPPORTED"
STANDBY_NO_QMI_NAS_SERVER: str = "STANDBY_NO_QMI_NAS_SERVER"
STANDBY_QRTR_TIMEOUT: str = "STANDBY_QRTR_TIMEOUT"
STANDBY_QRTR_ERROR: str = "STANDBY_QRTR_ERROR"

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

# 3GPP TS 36.101 Table 5.7.3-1 E-UTRA DL EARFCN ranges -> E-UTRA band number.
_EUTRA_DL_EARFCN_BANDS: Tuple[Tuple[int, int, int], ...] = (
    (0, 599, 1),
    (600, 1199, 2),
    (1200, 1949, 3),
    (1950, 2399, 4),
    (2400, 2649, 5),
    (2750, 3449, 7),
    (3450, 3799, 8),
    (3800, 4149, 9),
    (4150, 4749, 10),
    (4750, 4949, 11),
    (5010, 5179, 12),
    (5180, 5279, 13),
    (5280, 5379, 14),
    (5730, 5849, 17),
    (5850, 5999, 18),
    (6000, 6149, 19),
    (6150, 6449, 20),
    (6450, 6599, 21),
    (6600, 7399, 22),
    (7500, 7699, 23),
    (7700, 8039, 24),
    (8040, 8689, 25),
    (8690, 9039, 26),
    (9040, 9209, 27),
    (9210, 9659, 28),
    (9660, 9769, 29),
    (9770, 9869, 30),
    (9870, 9919, 31),
    (9920, 10359, 32),
    (36000, 36199, 33),
    (36200, 36349, 34),
    (36350, 36949, 35),
    (36950, 37549, 36),
    (37550, 37749, 37),
    (37750, 38249, 38),
    (38250, 38649, 39),
    (38650, 39649, 40),
    (39650, 41589, 41),
    (41590, 43589, 42),
    (43590, 45589, 43),
    (45590, 46589, 44),
    (46590, 46789, 45),
    (46790, 54539, 46),
    (54540, 55239, 47),
    (55240, 56739, 48),
    (65536, 66435, 65),
    (66436, 67335, 66),
    (67336, 67535, 67),
    (67536, 67835, 68),
    (67836, 68335, 69),
    (68336, 68585, 70),
    (68586, 68935, 71),
)


def earfcn_to_lte_band(earfcn: int) -> Optional[str]:
    """Map a 3GPP TS 36.101 downlink EARFCN to an E-UTRA band label (e.g. ``'B7'``)."""
    if isinstance(earfcn, bool) or not isinstance(earfcn, int) or earfcn < 0:
        return None
    for low, high, band in _EUTRA_DL_EARFCN_BANDS:
        if low <= earfcn <= high:
            return f"B{band}"
    return None


def qmi_active_band_to_lte_band(active_band_class: int) -> Optional[str]:
    """Map a QMI NAS ``active_band_class`` enum (120..162 = E-UTRA B1..B43) to ``'B<n>'``."""
    if isinstance(active_band_class, bool) or not isinstance(active_band_class, int):
        return None
    if 120 <= active_band_class <= 162:
        return f"B{active_band_class - 119}"
    if active_band_class == 250:
        return "B66"
    if active_band_class == 255:
        return "B71"
    return None


def _default_socket_factory(family: int, sock_type: int) -> Any:
    return socket.socket(family, sock_type)


def probe_qrtr_support(
    *,
    socket_factory: Optional[Callable[[int, int], Any]] = None,
) -> Tuple[bool, Optional[str]]:
    """Probe whether the host kernel supports ``AF_QIPCRTR`` (42) datagram sockets."""
    factory = _default_socket_factory if socket_factory is None else socket_factory
    sock = None
    try:
        sock = factory(AF_QIPCRTR, socket.SOCK_DGRAM)
        return True, None
    except OSError as exc:
        err_name = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno else str(exc)
        return False, err_name
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def encode_qrtr_ctrl_pkt(
    cmd: int,
    service: int = 0,
    instance: int = 0,
    node: int = 0,
    port: int = 0,
) -> bytes:
    """Encode a 20-byte Linux ``struct qrtr_ctrl_pkt`` (little-endian)."""
    return struct.pack(
        "<IIIII",
        cmd & 0xFFFFFFFF,
        service & 0xFFFFFFFF,
        instance & 0xFFFFFFFF,
        node & 0xFFFFFFFF,
        port & 0xFFFFFFFF,
    )


def decode_qrtr_ctrl_pkt(data: bytes) -> Dict[str, int]:
    """Decode a 20-byte Linux ``struct qrtr_ctrl_pkt``."""
    if len(data) < 20:
        raise ValueError(f"QRTR control packet too short: {len(data)} bytes (need 20)")
    cmd, service, instance, node, port = struct.unpack_from("<IIIII", data, 0)
    return {
        "cmd": cmd,
        "service": service,
        "instance": instance,
        "node": node,
        "port": port,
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
    msg_id: int,
    txn_id: int,
    tlvs: Optional[Mapping[int, bytes]] = None,
    *,
    flags: int = QMI_SDU_FLAG_REQUEST,
) -> bytes:
    """Encode a headerless QMI service SDU for transport over ``AF_QIPCRTR``."""
    tlv_bytes = b""
    if tlvs:
        for tlv_type, value in tlvs.items():
            tlv_bytes += encode_tlv(tlv_type, value)
    header = struct.pack(
        "<BHHH",
        flags & 0xFF,
        txn_id & 0xFFFF,
        msg_id & 0xFFFF,
        len(tlv_bytes) & 0xFFFF,
    )
    return header + tlv_bytes


def decode_qmi_sdu(frame: bytes) -> Dict[str, Any]:
    """Decode a headerless QMI service SDU received over ``AF_QIPCRTR``."""
    if len(frame) < 7:
        raise ValueError(f"QMI SDU too short: {len(frame)} bytes (need >= 7)")
    flags, txn_id, msg_id, tlv_len = struct.unpack_from("<BHHH", frame, 0)
    tlv_payload = frame[7:]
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
        "flags": flags,
        "txn_id": txn_id,
        "msg_id": msg_id,
        "tlv_len": tlv_len,
        "tlvs": tlvs,
        "result_code": result_code,
        "error_code": error_code,
    }


def decode_nas_serving_system(decoded: Mapping[str, Any]) -> Dict[str, Any]:
    """Decode ``QMI_NAS_GET_SERVING_SYSTEM`` (``0x0024``) TLVs."""
    tlvs: Mapping[int, bytes] = decoded.get("tlvs", {})
    ok = decoded.get("result_code") == 0
    reg_state: Optional[str] = None
    radio_interfaces: List[str] = []
    mcc: Optional[int] = None
    mnc: Optional[int] = None
    cell_id: Optional[int] = None
    enodeb: Optional[int] = None
    tac: Optional[int] = None

    if ok and 0x01 in tlvs and len(tlvs[0x01]) >= 5:
        raw = tlvs[0x01]
        reg_state = NAS_REGISTRATION_STATES.get(raw[0], f"unknown_{raw[0]}")
        count = raw[4]
        for idx in range(min(count, len(raw) - 5)):
            rat_code = raw[5 + idx]
            radio_interfaces.append(
                NAS_RADIO_INTERFACES.get(rat_code, f"RAT_0x{rat_code:02X}")
            )

    if ok and 0x12 in tlvs and len(tlvs[0x12]) >= 4:
        mcc, mnc = struct.unpack_from("<HH", tlvs[0x12], 0)

    if ok and 0x1D in tlvs and len(tlvs[0x1D]) >= 4:
        (raw_cid,) = struct.unpack_from("<I", tlvs[0x1D], 0)
        if raw_cid != 0xFFFFFFFF:
            cell_id = raw_cid
            enodeb = raw_cid >> 8

    if ok and 0x24 in tlvs and len(tlvs[0x24]) >= 2:
        (raw_tac,) = struct.unpack_from("<H", tlvs[0x24], 0)
        if raw_tac != 0xFFFF:
            tac = raw_tac

    return {
        "ok": ok,
        "error_code": decoded.get("error_code"),
        "registration_state": reg_state,
        "radio_interfaces": radio_interfaces,
        "mcc": mcc,
        "mnc": mnc,
        "tac": tac,
        "cell_id": cell_id,
        "enodeb": enodeb,
    }


def decode_nas_signal_info(decoded: Mapping[str, Any]) -> Dict[str, Any]:
    """Decode ``QMI_NAS_GET_SIGNAL_INFO`` (``0x004F``) LTE signal TLV ``0x14``."""
    tlvs: Mapping[int, bytes] = decoded.get("tlvs", {})
    ok = decoded.get("result_code") == 0
    rssi: Optional[int] = None
    rsrq: Optional[int] = None
    rsrp: Optional[int] = None
    snr_db: Optional[float] = None

    # TLV 0x14: LTE Signal Strength (<bbhh: rssi int8, rsrq int8, rsrp int16, snr int16*0.1dB)
    if ok and 0x14 in tlvs and len(tlvs[0x14]) >= 6:
        raw_rssi, raw_rsrq, raw_rsrp, raw_snr = struct.unpack_from("<bbhh", tlvs[0x14], 0)
        if raw_rssi != -128:
            rssi = int(raw_rssi)
        if raw_rsrq != -128:
            rsrq = int(raw_rsrq)
        if raw_rsrp != -32768:
            rsrp = int(raw_rsrp)
        if raw_snr != -32768:
            snr_db = round(raw_snr / 10.0, 1)

    return {
        "ok": ok,
        "error_code": decoded.get("error_code"),
        "rssi": rssi,
        "rsrq": rsrq,
        "rsrp": rsrp,
        "snr_db": snr_db,
    }


def decode_nas_cell_location_info(decoded: Mapping[str, Any]) -> Dict[str, Any]:
    """Decode ``QMI_NAS_GET_CELL_LOCATION_INFO`` (``0x0043``) LTE TLV ``0x13``."""
    tlvs: Mapping[int, bytes] = decoded.get("tlvs", {})
    ok = decoded.get("result_code") == 0
    pci: Optional[int] = None
    earfcn: Optional[int] = None
    tac: Optional[int] = None
    cell_id: Optional[int] = None
    enodeb: Optional[int] = None
    band: Optional[str] = None
    cell_rsrp: Optional[float] = None
    cell_rsrq: Optional[float] = None
    cell_rssi: Optional[float] = None

    # TLV 0x13: Intrafrequency LTE Info v2
    # Layout: ue_in_idle(B), plmn(3s), tac(H), global_cell_id(I),
    #         earfcn(H), serving_cell_id/pci(H), priorities(4B), cells_len(B)
    if ok and 0x13 in tlvs and len(tlvs[0x13]) >= 14:
        raw = tlvs[0x13]
        _ue_idle, _plmn, raw_tac, raw_cid, raw_earfcn, raw_pci = struct.unpack_from(
            "<B3sHIHH", raw, 0
        )
        if raw_tac != 0xFFFF:
            tac = int(raw_tac)
        if raw_cid != 0xFFFFFFFF:
            cell_id = int(raw_cid)
            enodeb = int(raw_cid >> 8)
        if raw_earfcn != 0xFFFF:
            earfcn = int(raw_earfcn)
        if raw_pci != 0xFFFF:
            pci = int(raw_pci)

        # Optional serving-cell entry in intra-freq cell list (offset 18: cells_len)
        if len(raw) >= 19:
            cells_len = raw[18]
            offset = 19
            for _ in range(cells_len):
                if offset + 10 > len(raw):
                    break
                entry_pci, raw_rsrq10, raw_rsrp10, raw_rssi10, _srxlev = struct.unpack_from(
                    "<Hhhhh", raw, offset
                )
                offset += 10
                if pci is not None and entry_pci == pci:
                    cell_rsrq = round(raw_rsrq10 / 10.0, 1)
                    cell_rsrp = round(raw_rsrp10 / 10.0, 1)
                    cell_rssi = round(raw_rssi10 / 10.0, 1)
                    break

    # Optional TLV 0x1D: Extended 32-bit EARFCN for bands > 65535 (e.g., B66, B71)
    if ok and 0x1D in tlvs and len(tlvs[0x1D]) >= 4:
        (ext_earfcn,) = struct.unpack_from("<I", tlvs[0x1D], 0)
        if ext_earfcn != 0xFFFFFFFF:
            earfcn = int(ext_earfcn)

    if earfcn is not None:
        band = earfcn_to_lte_band(earfcn)

    return {
        "ok": ok,
        "error_code": decoded.get("error_code"),
        "pci": pci,
        "earfcn": earfcn,
        "tac": tac,
        "cell_id": cell_id,
        "enodeb": enodeb,
        "band": band,
        "rsrp": cell_rsrp,
        "rsrq": cell_rsrq,
        "rssi": cell_rssi,
    }


def decode_nas_rf_band_info(decoded: Mapping[str, Any]) -> Dict[str, Any]:
    """Decode optional ``QMI_NAS_GET_RF_BAND_INFO`` (``0x0031``) LTE band TLV ``0x01``."""
    tlvs: Mapping[int, bytes] = decoded.get("tlvs", {})
    ok = decoded.get("result_code") == 0
    band: Optional[str] = None
    channel: Optional[int] = None

    if ok and 0x01 in tlvs and len(tlvs[0x01]) >= 6:
        raw = tlvs[0x01]
        count = raw[0]
        offset = 1
        for _ in range(count):
            if offset + 5 > len(raw):
                break
            rat, active_band, active_ch = struct.unpack_from("<BHH", raw, offset)
            offset += 5
            if rat == 0x08:  # LTE
                band = qmi_active_band_to_lte_band(active_band)
                channel = int(active_ch)
                break

    return {
        "ok": ok,
        "error_code": decoded.get("error_code"),
        "band": band,
        "channel": channel,
    }


def _sock_fileno(sock: Any) -> int:
    fn_method = getattr(sock, "fileno", None)
    if not callable(fn_method):
        return -1
    try:
        fd = int(fn_method())
    except (OSError, ValueError, TypeError):
        return -1
    return fd if fd >= 0 else -1


def _recvfrom_bounded(
    sock: Any,
    deadline: float,
    max_packet_bytes: int = DEFAULT_MAX_QRTR_PACKET_BYTES,
) -> Tuple[bytes, Any]:
    """Read a single datagram from ``sock`` bounded by ``deadline``."""
    fd = _sock_fileno(sock)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("QRTR socket receive timed out")
        if fd >= 0:
            readable, _, _ = select.select([fd], [], [], min(0.1, remaining))
            if not readable:
                continue
        else:
            settimeout = getattr(sock, "settimeout", None)
            if callable(settimeout):
                settimeout(remaining)
        try:
            data, addr = sock.recvfrom(max_packet_bytes)
            return data, addr
        except (socket.timeout, TimeoutError) as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError("QRTR socket receive timed out") from exc
            continue
        except BlockingIOError:
            continue


def _local_qrtr_node(sock: Any) -> int:
    getsockname = getattr(sock, "getsockname", None)
    if callable(getsockname):
        try:
            addr = getsockname()
            if isinstance(addr, tuple) and len(addr) >= 1 and isinstance(addr[0], int):
                return addr[0]
        except OSError:
            pass
    return 0


def lookup_qrtr_service(
    sock: Any,
    service_id: int,
    *,
    timeout_s: float = DEFAULT_QRTR_TIMEOUT_S,
    max_packets: int = DEFAULT_MAX_QRTR_PACKETS,
    max_packet_bytes: int = DEFAULT_MAX_QRTR_PACKET_BYTES,
) -> List[Tuple[int, int, int]]:
    """Query the QRTR control port for servers advertising ``service_id``.

    Returns a list of ``(instance, node, port)`` tuples.
    """
    ctrl_addr = (_local_qrtr_node(sock), QRTR_PORT_CTRL)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    servers: List[Tuple[int, int, int]] = []

    lookup_pkt = encode_qrtr_ctrl_pkt(QRTR_TYPE_NEW_LOOKUP, service=service_id)
    sock.sendto(lookup_pkt, ctrl_addr)

    try:
        for _ in range(max(1, int(max_packets))):
            try:
                raw, _addr = _recvfrom_bounded(sock, deadline, max_packet_bytes=max_packet_bytes)
            except TimeoutError:
                break
            if len(raw) < 20:
                continue
            ctrl = decode_qrtr_ctrl_pkt(raw)
            if ctrl["cmd"] != QRTR_TYPE_NEW_SERVER:
                continue
            # Sentinel packet (all zeros) terminates the QRTR lookup list
            if (
                ctrl["service"] == 0
                and ctrl["instance"] == 0
                and ctrl["node"] == 0
                and ctrl["port"] == 0
            ):
                break
            if ctrl["service"] == service_id:
                servers.append((ctrl["instance"], ctrl["node"], ctrl["port"]))
    finally:
        try:
            del_pkt = encode_qrtr_ctrl_pkt(QRTR_TYPE_DEL_LOOKUP, service=service_id)
            sock.sendto(del_pkt, ctrl_addr)
        except OSError:
            pass

    return servers


def _qmi_transact(
    sock: Any,
    server_addr: Tuple[int, int],
    msg_id: int,
    txn_id: int,
    *,
    tlvs: Optional[Mapping[int, bytes]] = None,
    timeout_s: float = DEFAULT_QRTR_TIMEOUT_S,
    max_packets: int = DEFAULT_MAX_QRTR_PACKETS,
    max_packet_bytes: int = DEFAULT_MAX_QRTR_PACKET_BYTES,
) -> Dict[str, Any]:
    """Send one QMI SDU request over QRTR and wait for the matching response."""
    req = encode_qmi_sdu(msg_id=msg_id, txn_id=txn_id, tlvs=tlvs)
    sock.sendto(req, server_addr)
    deadline = time.monotonic() + max(0.05, float(timeout_s))

    for _ in range(max(1, int(max_packets))):
        raw, _addr = _recvfrom_bounded(sock, deadline, max_packet_bytes=max_packet_bytes)
        try:
            decoded = decode_qmi_sdu(raw)
        except ValueError:
            continue
        if (
            decoded["flags"] == QMI_SDU_FLAG_RESPONSE
            and decoded["msg_id"] == msg_id
            and decoded["txn_id"] == txn_id
        ):
            return decoded

    raise TimeoutError(
        f"Timed out waiting for QMI response msg_id=0x{msg_id:04X} txn_id={txn_id}"
    )


def collect_qmi_nas_serving_cell(
    *,
    timeout_s: float = DEFAULT_QRTR_TIMEOUT_S,
    max_packets: int = DEFAULT_MAX_QRTR_PACKETS,
    max_packet_bytes: int = DEFAULT_MAX_QRTR_PACKET_BYTES,
    socket_factory: Optional[Callable[[int, int], Any]] = None,
) -> Dict[str, Any]:
    """Collect live LTE serving-cell fields over ``AF_QIPCRTR`` QMI-NAS (``0x03``).

    Queries ``GetServingSystem`` (``0x0024``), ``GetSignalInfo`` (``0x004F``),
    and ``GetCellLocationInfo`` (``0x0043``). Never fabricates telemetry; returns
    ``STATUS_STANDBY`` when ``AF_QIPCRTR`` is unsupported, no NAS server is
    advertised, or the modem does not respond within ``timeout_s``.
    """
    factory = _default_socket_factory if socket_factory is None else socket_factory
    sock = None
    try:
        sock = factory(AF_QIPCRTR, socket.SOCK_DGRAM)
    except OSError as exc:
        err_name = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno else str(exc)
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_QRTR_UNSUPPORTED,
            "qrtr_available": False,
            "error": err_name,
            "qmi_fields": {},
            "detail": f"AF_QIPCRTR socket unavailable ({err_name}); degrading to STANDBY.",
        }

    try:
        per_step_timeout = max(0.05, float(timeout_s))
        servers = lookup_qrtr_service(
            sock,
            QMI_SVC_NAS,
            timeout_s=per_step_timeout,
            max_packets=max_packets,
            max_packet_bytes=max_packet_bytes,
        )
        if not servers:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_QMI_NAS_SERVER,
                "qrtr_available": True,
                "nas_servers": [],
                "qmi_fields": {},
                "detail": "No QMI NAS (service 0x03) server advertised on QRTR.",
            }

        instance, node, port = servers[0]
        server_addr = (node, port)
        responses: Dict[str, Dict[str, Any]] = {}
        errors: Dict[str, str] = {}
        txn_id = 1

        queries: Sequence[Tuple[str, int, Callable[[Mapping[str, Any]], Dict[str, Any]]]] = (
            ("serving_system", QMI_NAS_GET_SERVING_SYSTEM, decode_nas_serving_system),
            ("signal_info", QMI_NAS_GET_SIGNAL_INFO, decode_nas_signal_info),
            ("cell_location_info", QMI_NAS_GET_CELL_LOCATION_INFO, decode_nas_cell_location_info),
        )

        for name, msg_id, decoder in queries:
            try:
                raw_resp = _qmi_transact(
                    sock,
                    server_addr,
                    msg_id,
                    txn_id,
                    timeout_s=per_step_timeout,
                    max_packets=max_packets,
                    max_packet_bytes=max_packet_bytes,
                )
                responses[name] = decoder(raw_resp)
            except TimeoutError as exc:
                errors[name] = f"timeout: {exc}"
            except (OSError, ValueError) as exc:
                errors[name] = str(exc)
            txn_id += 1

        if not responses:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_QRTR_TIMEOUT,
                "qrtr_available": True,
                "nas_server": {"instance": instance, "node": node, "port": port},
                "qmi_fields": {},
                "errors": errors,
                "detail": "QMI NAS server did not reply to any query before timeout.",
            }

        ss = responses.get("serving_system", {})
        sig = responses.get("signal_info", {})
        cell = responses.get("cell_location_info", {})

        qmi_fields: Dict[str, Any] = {}
        if cell.get("pci") is not None:
            qmi_fields["pci"] = cell["pci"]
        if cell.get("earfcn") is not None:
            qmi_fields["earfcn"] = cell["earfcn"]

        tac = cell.get("tac") if cell.get("tac") is not None else ss.get("tac")
        if tac is not None:
            qmi_fields["tac"] = tac

        cell_id = cell.get("cell_id") if cell.get("cell_id") is not None else ss.get("cell_id")
        if cell_id is not None:
            qmi_fields["cell_id"] = cell_id

        enodeb = cell.get("enodeb") if cell.get("enodeb") is not None else ss.get("enodeb")
        if enodeb is not None:
            qmi_fields["enodeb"] = enodeb

        band = cell.get("band")
        if band is not None:
            qmi_fields["band"] = band

        rsrp = sig.get("rsrp") if sig.get("rsrp") is not None else cell.get("rsrp")
        if rsrp is not None:
            qmi_fields["rsrp"] = rsrp

        rsrq = sig.get("rsrq") if sig.get("rsrq") is not None else cell.get("rsrq")
        if rsrq is not None:
            qmi_fields["rsrq"] = rsrq

        rssi = sig.get("rssi") if sig.get("rssi") is not None else cell.get("rssi")
        if rssi is not None:
            qmi_fields["rssi"] = rssi

        return {
            "status": STATUS_OK,
            "reason": "OK",
            "qrtr_available": True,
            "nas_server": {"instance": instance, "node": node, "port": port},
            "qmi_fields": qmi_fields,
            "responses": responses,
            "errors": errors,
        }
    except OSError as exc:
        err_name = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno else str(exc)
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_QRTR_ERROR,
            "qrtr_available": True,
            "error": err_name,
            "qmi_fields": {},
            "detail": f"QRTR transport error ({err_name}); degrading to STANDBY.",
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
