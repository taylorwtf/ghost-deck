#!/usr/bin/env python3
# -*- encoding: utf-8 -*-
"""Stateful Qualcomm DIAG pseudo-HDLC stream framer and CRC-16/X-25 helpers."""

from logging import warning as _default_warning
from struct import pack, unpack
from typing import Callable, Dict, Iterator, Optional

ESCAPE_BYTE = 0x7D
TRAILER_BYTE = 0x7E
ESCAPE_CHAR = b'\x7d'
TRAILER_CHAR = b'\x7e'
ESCAPE_XOR = 0x20

DEFAULT_MAX_FRAME_SIZE = 65536
MIN_UNESCAPED_FRAME_LEN = 3  # At least 1-byte DIAG payload + 2-byte CRC-16


def _build_crc16_table():
    table = []
    for byte_val in range(256):
        crc = byte_val
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
        table.append(crc)
    return tuple(table)


_CRC16_TABLE = _build_crc16_table()


def _crc16_x25_pure(data: bytes) -> int:
    crc = 0xFFFF
    table = _CRC16_TABLE
    for byte_val in data:
        crc = (crc >> 8) ^ table[(crc ^ byte_val) & 0xFF]
    return crc ^ 0xFFFF


def _resolve_ccitt_crc16() -> Callable[[bytes], int]:
    try:
        from crcmod import mkCrcFun

        candidate = mkCrcFun(0x11021, initCrc=0, xorOut=0xFFFF)
        # Guard against dummy test stubs that do not implement CRC-16/X-25.
        if candidate(b'123456789') == 0x906E:
            return candidate
    except Exception:
        pass
    return _crc16_x25_pure


ccitt_crc16 = _resolve_ccitt_crc16()


def hdlc_unescape(frame: bytes) -> Optional[bytes]:
    """Single-pass HDLC unescape of 0x7d sequences.

    Returns None if the frame ends with a dangling 0x7d escape byte.
    """
    if ESCAPE_BYTE not in frame:
        return bytes(frame)

    out = bytearray()
    idx = 0
    length = len(frame)
    while idx < length:
        byte_val = frame[idx]
        if byte_val == ESCAPE_BYTE:
            if idx + 1 >= length:
                return None
            out.append(frame[idx + 1] ^ ESCAPE_XOR)
            idx += 2
        else:
            out.append(byte_val)
            idx += 1
    return bytes(out)


def hdlc_escape_and_frame(
    payload: bytes,
    crc_fn: Optional[Callable[[bytes], int]] = None,
) -> bytes:
    """Append CRC-16/X-25, escape 0x7d/0x7e bytes, and append 0x7e trailer."""
    compute_crc = crc_fn or ccitt_crc16
    raw = payload + pack('<H', compute_crc(payload))
    out = bytearray()
    for byte_val in raw:
        if byte_val == ESCAPE_BYTE or byte_val == TRAILER_BYTE:
            out.append(ESCAPE_BYTE)
            out.append(byte_val ^ ESCAPE_XOR)
        else:
            out.append(byte_val)
    out.append(TRAILER_BYTE)
    return bytes(out)


class HdlcStreamFramer:
    """Stateful, bounded-memory Qualcomm DIAG pseudo-HDLC stream deframer.

    Accepts arbitrary byte chunks via ``feed(chunk)``, splits on ``0x7e``,
    performs single-pass ``0x7d`` unescaping, enforces ``len >= 3`` after
    unescaping, verifies CRC-16/X-25, and yields valid raw DIAG payloads
    while counting dropped frames by category.
    """

    def __init__(
        self,
        max_frame_size: int = DEFAULT_MAX_FRAME_SIZE,
        warn_fn: Optional[Callable[..., None]] = None,
        crc_fn: Optional[Callable[[bytes], int]] = None,
    ) -> None:
        if max_frame_size < MIN_UNESCAPED_FRAME_LEN + 1:
            raise ValueError(
                'max_frame_size must be at least %d'
                % (MIN_UNESCAPED_FRAME_LEN + 1)
            )
        self.max_frame_size = max_frame_size
        self._warn_fn = warn_fn
        self._crc_fn = crc_fn or ccitt_crc16

        self._buffer = bytearray()
        self._discarding_oversized = False

        self.valid_frames = 0
        self.dropped_frames = 0
        self.empty_frames = 0
        self.short_frames = 0
        self.malformed_escape_frames = 0
        self.bad_crc_frames = 0
        self.oversized_frames = 0

    def _warn(self, msg: str, *args) -> None:
        fn = self._warn_fn if self._warn_fn is not None else _default_warning
        fn(msg, *args)

    def reset(self) -> None:
        """Discard any buffered partial frame state (counters are preserved)."""
        self._buffer.clear()
        self._discarding_oversized = False

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    @property
    def stats(self) -> Dict[str, int]:
        return {
            'valid_frames': self.valid_frames,
            'dropped_frames': self.dropped_frames,
            'empty_frames': self.empty_frames,
            'short_frames': self.short_frames,
            'malformed_escape_frames': self.malformed_escape_frames,
            'bad_crc_frames': self.bad_crc_frames,
            'oversized_frames': self.oversized_frames,
        }

    def _record_oversized(self) -> None:
        self.oversized_frames += 1
        self.dropped_frames += 1
        self._warn(
            'Diag frame exceeded maximum size of %d bytes without trailer; '
            'discarding oversized data until next 0x7e (dropped=%d).',
            self.max_frame_size,
            self.dropped_frames,
        )

    def _decode_raw_frame(self, raw_frame: bytes) -> Optional[bytes]:
        if not raw_frame:
            self.empty_frames += 1
            self.dropped_frames += 1
            self._warn('(Received an empty diag frame)')
            return None

        unescaped = hdlc_unescape(raw_frame)
        if unescaped is None:
            self.malformed_escape_frames += 1
            self.dropped_frames += 1
            self._warn(
                'Dropping HDLC frame with dangling escape byte (raw_len=%d, dropped=%d)',
                len(raw_frame),
                self.dropped_frames,
            )
            return None

        if len(unescaped) < MIN_UNESCAPED_FRAME_LEN:
            self.short_frames += 1
            self.dropped_frames += 1
            self._warn(
                'Dropping too short Diag frame after unescaping: %d bytes (minimum %d, dropped=%d)',
                len(unescaped),
                MIN_UNESCAPED_FRAME_LEN,
                self.dropped_frames,
            )
            return None

        body = unescaped[:-2]
        received_crc = unpack('<H', unescaped[-2:])[0]
        expected_crc = self._crc_fn(body)
        if received_crc != expected_crc:
            self.bad_crc_frames += 1
            self.dropped_frames += 1
            self._warn(
                'Ignoring (partial?) frame: Wrong CRC: %s (is: %04x, should be: %04x, dropped=%d)',
                repr(body),
                received_crc,
                expected_crc,
                self.dropped_frames,
            )
            return None

        self.valid_frames += 1
        return body

    def feed(self, chunk: bytes) -> Iterator[bytes]:
        """Feed an arbitrary byte chunk and yield each valid unframed payload."""
        if not chunk:
            return

        offset = 0
        chunk_len = len(chunk)

        while offset < chunk_len:
            trailer_pos = chunk.find(TRAILER_CHAR, offset)

            if self._discarding_oversized:
                if trailer_pos == -1:
                    return
                self._discarding_oversized = False
                offset = trailer_pos + 1
                continue

            if trailer_pos == -1:
                remaining_len = chunk_len - offset
                if len(self._buffer) + remaining_len > self.max_frame_size:
                    self._buffer.clear()
                    self._discarding_oversized = True
                    self._record_oversized()
                    return
                self._buffer.extend(chunk[offset:])
                return

            # Include the trailer byte in max_frame_size accounting to match
            # bounded frame limits consistently.
            segment_with_trailer_len = trailer_pos + 1 - offset
            if len(self._buffer) + segment_with_trailer_len > self.max_frame_size:
                self._buffer.clear()
                self._record_oversized()
                offset = trailer_pos + 1
                continue

            if self._buffer:
                self._buffer.extend(chunk[offset:trailer_pos])
                raw_frame = bytes(self._buffer)
                self._buffer.clear()
            else:
                raw_frame = bytes(chunk[offset:trailer_pos])

            offset = trailer_pos + 1

            payload = self._decode_raw_frame(raw_frame)
            if payload is not None:
                yield payload
