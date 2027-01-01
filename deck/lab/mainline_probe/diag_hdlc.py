"""Bounded pure-Python stdlib ``/dev/diag`` HDLC frame reader for ``mainline_probe``.

Reads framed Qualcomm DIAG log packets from ``/dev/diag`` (or an injected byte
stream transport) using only Python 3 standard library modules (``fcntl``,
``os``, ``select``, ``struct``), without requiring QCSuper or external binaries.

Targets Ghost Deck's required LTE DIAG log codes:
- ``0xB0C0``: LTE RRC OTA / MIB / SIB1 broadcast frames
- ``0xB112``: LTE PHY RSSI frames

Guardrails:
- OFFLINE-FIRST: Python 3 stdlib only; zero third-party dependencies.
- ZERO-MOCK: Never fabricates ``/dev/diag`` frames or log counts. Returns
  ``STANDBY`` cleanly when ``/dev/diag`` is absent or inaccessible.
- BOUNDED I/O: Strict read timeouts, byte caps, and frame caps so a stalled
  or flooding modem cannot hang ``mainline_probe`` or hold ``LabInstanceLock``.
"""

from __future__ import annotations

import errno
import fcntl
import os
import select
import struct
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import STATUS_OK, STATUS_STANDBY

# Qualcomm DIAG HDLC framing constants
HDLC_FLAG: int = 0x7E
HDLC_ESCAPE: int = 0x7D
HDLC_ESCAPE_XOR: int = 0x20

# Qualcomm DIAG opcodes and log config constants
DIAG_LOG_F: int = 0x10  # 16
DIAG_LOG_CONFIG_F: int = 0x73  # 115
LOG_CONFIG_SET_MASK_OP: int = 3

# Linux /dev/diag ioctl & memory-device framing constants
DIAG_IOCTL_SWITCH_LOGGING: int = 7
DIAG_MEMORY_DEVICE_MODE: int = 2
DIAG_USER_SPACE_DATA_TYPE: int = 0x00000020

# Ghost Deck required LTE DIAG log codes
LOG_LTE_RRC_OTA: int = 0xB0C0
LOG_LTE_PHY_RSSI: int = 0xB112
DEFAULT_TARGET_LOG_CODES: Tuple[int, ...] = (LOG_LTE_RRC_OTA, LOG_LTE_PHY_RSSI)

# Bounded I/O defaults
DEFAULT_DIAG_DEVICE: str = "/dev/diag"
DEFAULT_DIAG_TIMEOUT_S: float = 1.5
DEFAULT_DIAG_MAX_BYTES: int = 256 * 1024
DEFAULT_DIAG_MAX_FRAMES: int = 1024
DEFAULT_DIAG_MAX_FRAME_BYTES: int = 16384
DEFAULT_DIAG_READ_CHUNK: int = 4096

# Standby reason codes
STANDBY_DIAG_DEVICE_MISSING: str = "STANDBY_DIAG_DEVICE_MISSING"
STANDBY_DIAG_OPEN_FAILED: str = "STANDBY_DIAG_OPEN_FAILED"


def crc16_x25(data: bytes) -> int:
    """Compute CRC-16/X.25 (CCITT-16 reflected, poly 0x8408, init 0xFFFF, xorout 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc ^ 0xFFFF


def hdlc_encode(payload: bytes) -> bytes:
    """Append CRC-16/X.25, escape ``0x7E``/``0x7D``, and terminate with ``0x7E``."""
    raw = payload + struct.pack("<H", crc16_x25(payload))
    out = bytearray()
    for byte in raw:
        if byte in (HDLC_FLAG, HDLC_ESCAPE):
            out.append(HDLC_ESCAPE)
            out.append(byte ^ HDLC_ESCAPE_XOR)
        else:
            out.append(byte)
    out.append(HDLC_FLAG)
    return bytes(out)


def hdlc_decode(frame: bytes, *, verify_crc: bool = True) -> bytes:
    """Unescape an HDLC frame and optionally verify its trailing CRC-16/X.25."""
    trimmed = frame.strip(bytes((HDLC_FLAG,)))
    if not trimmed:
        raise ValueError("Empty HDLC frame")

    unescaped = bytearray()
    idx = 0
    total = len(trimmed)
    while idx < total:
        byte = trimmed[idx]
        if byte == HDLC_ESCAPE:
            idx += 1
            if idx >= total:
                raise ValueError("Truncated HDLC escape sequence")
            unescaped.append(trimmed[idx] ^ HDLC_ESCAPE_XOR)
        else:
            unescaped.append(byte)
        idx += 1

    if len(unescaped) < 3:
        raise ValueError(f"HDLC payload too short: {len(unescaped)} bytes (need >= 3)")

    payload = bytes(unescaped[:-2])
    (received_crc,) = struct.unpack_from("<H", unescaped, len(unescaped) - 2)
    if verify_crc:
        expected_crc = crc16_x25(payload)
        if received_crc != expected_crc:
            raise ValueError(
                f"HDLC CRC-16 mismatch: got 0x{received_crc:04X}, expected 0x{expected_crc:04X}"
            )
    return payload


class HdlcFrameExtractor:
    """Bounded streaming extractor for ``0x7E``-delimited HDLC frames."""

    def __init__(self, max_frame_bytes: int = DEFAULT_DIAG_MAX_FRAME_BYTES) -> None:
        self.max_frame_bytes = max(64, int(max_frame_bytes))
        self._buf = bytearray()
        self._discarding = False
        self.dropped_oversized = 0

    def feed(self, chunk: bytes) -> List[bytes]:
        """Feed raw bytes and return any complete HDLC frames (without ``0x7E``)."""
        frames: List[bytes] = []
        for byte in chunk:
            if byte == HDLC_FLAG:
                if self._discarding:
                    self._discarding = False
                    self._buf.clear()
                elif self._buf:
                    frames.append(bytes(self._buf))
                    self._buf.clear()
                continue
            if self._discarding:
                continue
            if len(self._buf) >= self.max_frame_bytes:
                self._buf.clear()
                self._discarding = True
                self.dropped_oversized += 1
                continue
            self._buf.append(byte)
        return frames


def build_diag_log_mask_command(
    log_codes: Sequence[int] = DEFAULT_TARGET_LOG_CODES,
) -> List[bytes]:
    """Build HDLC-framed ``DIAG_LOG_CONFIG_F`` ``SET_MASK`` commands grouped by equipment ID."""
    by_equip: Dict[int, List[int]] = {}
    for code in log_codes:
        equip_id = (int(code) >> 12) & 0x0F
        item_id = int(code) & 0x0FFF
        by_equip.setdefault(equip_id, []).append(item_id)

    commands: List[bytes] = []
    for equip_id, items in sorted(by_equip.items()):
        max_item = max(items)
        num_items = max_item + 1
        mask_len = (num_items + 7) // 8
        mask = bytearray(mask_len)
        for item in items:
            mask[item // 8] |= 1 << (item % 8)
        payload = (
            struct.pack("<B3xIII", DIAG_LOG_CONFIG_F, LOG_CONFIG_SET_MASK_OP, equip_id, num_items)
            + bytes(mask)
        )
        commands.append(hdlc_encode(payload))
    return commands


def parse_diag_log_packet(unframed: bytes) -> Optional[Dict[str, Any]]:
    """Parse an unframed ``DIAG_LOG_F`` (``0x10``) packet header.

    Returns ``None`` for non-log opcodes, or raises ``ValueError`` for malformed
    ``DIAG_LOG_F`` headers.
    """
    if not unframed:
        raise ValueError("Empty unframed DIAG packet")
    opcode = unframed[0]
    if opcode != DIAG_LOG_F:
        return None

    payload = unframed[1:]
    outer_hdr_size = 3  # <BH
    inner_hdr_size = 12  # <HHQ
    if len(payload) < outer_hdr_size + inner_hdr_size:
        raise ValueError(
            f"Truncated DIAG_LOG_F packet: {len(payload)} bytes (need >= {outer_hdr_size + inner_hdr_size})"
        )

    pending_msgs, outer_len = struct.unpack_from("<BH", payload, 0)
    inner = payload[outer_hdr_size:]
    inner_len, log_code, log_time = struct.unpack_from("<HHQ", inner, 0)
    if inner_len < inner_hdr_size:
        raise ValueError(
            f"Invalid DIAG_LOG_F inner length {inner_len} (< {inner_hdr_size}) for 0x{log_code:04X}"
        )
    if len(inner) < inner_len:
        raise ValueError(
            f"Truncated DIAG_LOG_F 0x{log_code:04X}: inner length {inner_len} > {len(inner)}"
        )

    return {
        "opcode": opcode,
        "pending_msgs": pending_msgs,
        "outer_length": outer_len,
        "inner_length": inner_len,
        "log_code": log_code,
        "log_code_hex": f"0x{log_code:04X}",
        "log_time": log_time,
        "body": inner[inner_hdr_size:inner_len],
    }


def unwrap_diag_read_chunk(chunk: bytes) -> bytes:
    """Unwrap Linux ``/dev/diag`` ``USER_SPACE_DATA_TYPE`` envelopes if present.

    If ``chunk`` does not begin with a valid ``USER_SPACE_DATA_TYPE`` header,
    returns ``chunk`` unchanged as a raw HDLC byte stream.
    """
    if len(chunk) >= 8:
        data_type, num_packets = struct.unpack_from("<II", chunk, 0)
        if data_type == DIAG_USER_SPACE_DATA_TYPE and 1 <= num_packets <= 512:
            offset = 8
            extracted = bytearray()
            valid = True
            for _ in range(num_packets):
                if offset + 4 > len(chunk):
                    valid = False
                    break
                (pkt_len,) = struct.unpack_from("<I", chunk, offset)
                offset += 4
                if pkt_len == 0 or offset + pkt_len > len(chunk):
                    valid = False
                    break
                extracted.extend(chunk[offset : offset + pkt_len])
                offset += pkt_len
            if valid and offset == len(chunk):
                return bytes(extracted)
    return chunk


def _stream_fileno(stream: Any) -> int:
    fn_method = getattr(stream, "fileno", None)
    if not callable(fn_method):
        return -1
    try:
        fd = int(fn_method())
    except (OSError, ValueError, TypeError):
        return -1
    return fd if fd >= 0 else -1


def _try_switch_diag_logging_mode(fd: int) -> bool:
    """Best-effort ``DIAG_IOCTL_SWITCH_LOGGING`` to ``MEMORY_DEVICE_MODE``."""
    try:
        mode_arg = struct.pack("<I", DIAG_MEMORY_DEVICE_MODE)
        fcntl.ioctl(fd, DIAG_IOCTL_SWITCH_LOGGING, mode_arg)
        return True
    except OSError:
        return False


def collect_diag_log_counts(
    *,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    target_codes: Sequence[int] = DEFAULT_TARGET_LOG_CODES,
    timeout_s: float = DEFAULT_DIAG_TIMEOUT_S,
    max_bytes: int = DEFAULT_DIAG_MAX_BYTES,
    max_frames: int = DEFAULT_DIAG_MAX_FRAMES,
    max_frame_bytes: int = DEFAULT_DIAG_MAX_FRAME_BYTES,
    configure_mask: bool = True,
    verify_crc: bool = True,
    stream: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read framed HDLC packets from ``/dev/diag`` (or injected stream) with strict bounds.

    Counts observed ``0xB0C0`` and ``0xB112`` (or custom ``target_codes``) log
    packets. Never fabricates counts; returns ``STATUS_STANDBY`` when
    ``/dev/diag`` is absent or cannot be opened.
    """
    normalized_targets = tuple(int(c) & 0xFFFF for c in target_codes)
    counts: Dict[str, int] = {f"0x{code:04X}": 0 for code in normalized_targets}

    fd: Optional[int] = None
    owns_fd = False
    ioctl_switched = False
    mask_commands_sent = 0

    if stream is None:
        if not os.path.exists(diag_path):
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_DIAG_DEVICE_MISSING,
                "diag_path": diag_path,
                "diag_frames": counts,
                "total_frames_parsed": 0,
                "total_bytes_read": 0,
                "crc_errors": 0,
                "timed_out": False,
                "detail": f"DIAG device not present: {diag_path}",
            }
        try:
            open_flags = os.O_RDWR | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(diag_path, open_flags)
            owns_fd = True
        except OSError as exc:
            err_name = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno else str(exc)
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_DIAG_OPEN_FAILED,
                "diag_path": diag_path,
                "error": err_name,
                "diag_frames": counts,
                "total_frames_parsed": 0,
                "total_bytes_read": 0,
                "crc_errors": 0,
                "timed_out": False,
                "detail": f"Unable to open {diag_path} ({err_name}); degrading to STANDBY.",
            }

    try:
        if fd is not None:
            ioctl_switched = _try_switch_diag_logging_mode(fd)

        if configure_mask and normalized_targets:
            mask_cmds = build_diag_log_mask_command(normalized_targets)
            for cmd in mask_cmds:
                try:
                    if fd is not None:
                        os.write(fd, cmd)
                        mask_commands_sent += 1
                    elif stream is not None and callable(getattr(stream, "write", None)):
                        stream.write(cmd)
                        mask_commands_sent += 1
                except OSError:
                    break

        extractor = HdlcFrameExtractor(max_frame_bytes=max_frame_bytes)
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        byte_cap = max(1, int(max_bytes))
        frame_cap = max(1, int(max_frames))

        total_bytes_read = 0
        total_frames_parsed = 0
        crc_errors = 0
        other_log_frames = 0
        timed_out = False
        stream_fd = fd if fd is not None else _stream_fileno(stream)

        while total_bytes_read < byte_cap and total_frames_parsed < frame_cap:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break

            if stream_fd >= 0:
                readable, _, _ = select.select([stream_fd], [], [], min(0.05, remaining))
                if not readable:
                    continue

            to_read = min(DEFAULT_DIAG_READ_CHUNK, byte_cap - total_bytes_read)
            try:
                if fd is not None:
                    chunk = os.read(fd, to_read)
                else:
                    assert stream is not None
                    chunk = stream.read(to_read)
            except TimeoutError:
                timed_out = True
                break
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                break

            if not chunk:
                break

            total_bytes_read += len(chunk)
            payload_bytes = unwrap_diag_read_chunk(chunk)
            for raw_frame in extractor.feed(payload_bytes):
                if total_frames_parsed >= frame_cap:
                    break
                try:
                    unframed = hdlc_decode(raw_frame, verify_crc=verify_crc)
                except ValueError:
                    crc_errors += 1
                    continue
                total_frames_parsed += 1
                try:
                    parsed = parse_diag_log_packet(unframed)
                except ValueError:
                    continue
                if parsed is None:
                    continue
                code_hex = parsed["log_code_hex"]
                if code_hex in counts:
                    counts[code_hex] += 1
                else:
                    other_log_frames += 1

        return {
            "status": STATUS_OK,
            "reason": "OK",
            "diag_path": diag_path,
            "diag_frames": counts,
            "total_frames_parsed": total_frames_parsed,
            "total_bytes_read": total_bytes_read,
            "crc_errors": crc_errors,
            "dropped_oversized_frames": extractor.dropped_oversized,
            "other_log_frames": other_log_frames,
            "ioctl_switched": ioctl_switched,
            "mask_commands_sent": mask_commands_sent,
            "timed_out": timed_out,
        }
    finally:
        if owns_fd and fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
