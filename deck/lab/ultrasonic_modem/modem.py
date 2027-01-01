#!/usr/bin/python3
"""Stage 2: Half-duplex non-coherent BFSK and 4-FSK ultrasonic packet modem.

Features:
- Pure Python 3 standard library DSP (zero external dependencies, zero network calls).
- Non-coherent BFSK (1 bit/symbol) and 4-FSK (2 bits/symbol) targeting configurable
  carriers in the 18.5-21.5 kHz band (defaulting to Stage 1 sweep recommendations).
- Packet framing: Barker-13 synchronization preamble, 4-byte protected header
  (magic, version/flags, length, CRC-8), payload bytes, Hamming(7,4) or repetition-3
  FEC with block interleaving, and CRC-16-CCITT end-to-end verification.
- Half-duplex hardware TX (tinyplay) and RX (bounded 1.0-2.0 s tinycap) gated by
  ``DECK_LAB_ULTRASONIC_MODEM=1``, ``LabInstanceLock``, and non-blocking
  ``/root/deck/alsa_pcm0c8.lock`` coordination with ``deck/talk_ptt.py``.
"""

from __future__ import annotations

import argparse
import errno
import io
import json
import math
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
import wave
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab import acoustic_probe
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        atomic_write_bytes,
        lab_runtime_path,
    )
    from deck.lab.ultrasonic_modem import (
        ALSA_LOCK,
        DEFAULT_EVENTS_JSONL_PATH,
        DEFAULT_LOCK_FILE,
        DEFAULT_STORAGE_CAP_BYTES,
        DEFAULT_SWEEP_REPORT_PATH,
        DEFAULT_WINDOW_S,
        ENV_OPT_IN,
        MAX_WINDOW_S,
        MIN_WINDOW_S,
        MODULE_NAME,
        STANDBY,
        STANDBY_ALSA_BUSY,
        STANDBY_HF_UNUSABLE,
        STANDBY_NO_BINARY,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_UNSUPPORTED_RATE,
        TINYCAP,
        TINYPLAY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
        standby_report,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    for _p in (_repo_root, _lab_dir):
        if _p not in sys.path:
            sys.path.append(_p)
    from deck.lab import acoustic_probe  # type: ignore
    from deck.lab.runtime import (  # type: ignore
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        atomic_write_bytes,
        lab_runtime_path,
    )
    from deck.lab.ultrasonic_modem import (  # type: ignore
        ALSA_LOCK,
        DEFAULT_EVENTS_JSONL_PATH,
        DEFAULT_LOCK_FILE,
        DEFAULT_STORAGE_CAP_BYTES,
        DEFAULT_SWEEP_REPORT_PATH,
        DEFAULT_WINDOW_S,
        ENV_OPT_IN,
        MAX_WINDOW_S,
        MIN_WINDOW_S,
        MODULE_NAME,
        STANDBY,
        STANDBY_ALSA_BUSY,
        STANDBY_HF_UNUSABLE,
        STANDBY_NO_BINARY,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_UNSUPPORTED_RATE,
        TINYCAP,
        TINYPLAY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
        standby_report,
    )

PASSBAND_MIN_HZ = 18500.0
PASSBAND_MAX_HZ = 21500.0
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_BFSK_CARRIERS: Tuple[float, ...] = (19000.0, 20000.0)
DEFAULT_4FSK_CARRIERS: Tuple[float, ...] = (19000.0, 19500.0, 20000.0, 20500.0)
DEFAULT_AMPLITUDE = 0.5
MIN_SAMPLES_PER_SYMBOL = 2
MAX_CFO_HZ_LIMIT = 1000.0
MAX_SWEEP_REPORT_BYTES = 512 * 1024  # 512 KiB safety ceiling for sweep report JSON

BARKER_13: Tuple[int, ...] = (1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1)

FRAME_MAGIC = 0xA5
FRAME_VERSION = 1
FRAME_VERSION_FRAGMENT = 2
HEADER_BYTES = 4
FRAGMENT_HEADER_BYTES = 7
MAX_PAYLOAD_BYTES = 255
MAX_FRAGMENTS = 255
DEFAULT_RX_SESSION_TIMEOUT_S = 60.0

MOD_BFSK = "bfsk"
MOD_4FSK = "4fsk"
FEC_HAMMING74 = "hamming74"
FEC_REP3 = "rep3"

_MOD_TO_ID = {MOD_BFSK: 0, MOD_4FSK: 1}
_ID_TO_MOD = {0: MOD_BFSK, 1: MOD_4FSK}
_FEC_TO_ID = {FEC_HAMMING74: 0, FEC_REP3: 1}
_ID_TO_FEC = {0: FEC_HAMMING74, 1: FEC_REP3}


# ---------------------------------------------------------------------------
# Checksums (CRC-16-CCITT and CRC-8)
# ---------------------------------------------------------------------------


def crc16_ccitt(data: bytes) -> int:
    """Compute standard CRC-16-CCITT (poly=0x1021, init=0xFFFF, no final XOR)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def crc8(data: bytes) -> int:
    """Compute 8-bit CRC (poly=0x07, init=0x00) for header validation."""
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# ---------------------------------------------------------------------------
# Bit utilities, FEC (Hamming(7,4) and Repetition-3), and Block Interleaving
# ---------------------------------------------------------------------------


def bytes_to_bits(data: bytes) -> List[int]:
    bits: List[int] = []
    for byte in data:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    return bits


def bits_to_bytes(bits: Sequence[int]) -> bytes:
    out = bytearray()
    n = len(bits) - (len(bits) % 8)
    for i in range(0, n, 8):
        val = 0
        for j in range(8):
            val = (val << 1) | (bits[i + j] & 1)
        out.append(val)
    return bytes(out)


def hamming74_encode(data: bytes) -> List[int]:
    """Encode bytes using systematic Hamming(7,4) (codeword: p1,p2,d1,p3,d2,d3,d4)."""
    coded: List[int] = []
    for byte in data:
        for shift in (4, 0):
            nib = (byte >> shift) & 0x0F
            d1 = (nib >> 3) & 1
            d2 = (nib >> 2) & 1
            d3 = (nib >> 1) & 1
            d4 = nib & 1
            p1 = d1 ^ d2 ^ d4
            p2 = d1 ^ d3 ^ d4
            p3 = d2 ^ d3 ^ d4
            coded.extend((p1, p2, d1, p3, d2, d3, d4))
    return coded


def hamming74_decode(bits: Sequence[int]) -> Tuple[bytes, int]:
    """Decode Hamming(7,4) bit stream. Returns (decoded_bytes, corrected_bit_count)."""
    n_cw = len(bits) // 7
    data_bits: List[int] = []
    corrected = 0
    for i in range(n_cw):
        cw = [bits[i * 7 + j] & 1 for j in range(7)]
        s1 = cw[0] ^ cw[2] ^ cw[4] ^ cw[6]
        s2 = cw[1] ^ cw[2] ^ cw[5] ^ cw[6]
        s3 = cw[3] ^ cw[4] ^ cw[5] ^ cw[6]
        syndrome = s1 | (s2 << 1) | (s3 << 2)
        if syndrome != 0:
            cw[syndrome - 1] ^= 1
            corrected += 1
        data_bits.extend((cw[2], cw[4], cw[5], cw[6]))
    return bits_to_bytes(data_bits), corrected


def rep3_encode(data: bytes) -> List[int]:
    """Encode bytes using repetition-3 FEC (each bit repeated 3x)."""
    coded: List[int] = []
    for b in bytes_to_bits(data):
        coded.extend((b, b, b))
    return coded


def rep3_decode(bits: Sequence[int]) -> Tuple[bytes, int]:
    """Decode repetition-3 bit stream via majority vote. Returns (bytes, corrected_bits)."""
    n_triplets = len(bits) // 3
    data_bits: List[int] = []
    corrected = 0
    for i in range(n_triplets):
        s = (bits[i * 3] & 1) + (bits[i * 3 + 1] & 1) + (bits[i * 3 + 2] & 1)
        if s in (1, 2):
            corrected += 1
        data_bits.append(1 if s >= 2 else 0)
    return bits_to_bytes(data_bits), corrected


def fec_encode(data: bytes, fec: str = FEC_HAMMING74) -> List[int]:
    if fec == FEC_HAMMING74:
        return hamming74_encode(data)
    if fec == FEC_REP3:
        return rep3_encode(data)
    raise ValueError(f"Unsupported FEC scheme: {fec!r}")


def fec_decode(bits: Sequence[int], fec: str = FEC_HAMMING74) -> Tuple[bytes, int]:
    if fec == FEC_HAMMING74:
        return hamming74_decode(bits)
    if fec == FEC_REP3:
        return rep3_decode(bits)
    raise ValueError(f"Unsupported FEC scheme: {fec!r}")


def _codeword_len(fec: str) -> int:
    return 7 if fec == FEC_HAMMING74 else 3


def interleave_bits(bits: Sequence[int], cols: int) -> List[int]:
    """Deterministic block interleaver (rows x cols -> read column-major)."""
    if cols <= 1 or len(bits) <= cols or len(bits) % cols != 0:
        return list(bits)
    rows = len(bits) // cols
    out: List[int] = []
    for c in range(cols):
        for r in range(rows):
            out.append(bits[r * cols + c])
    return out


def deinterleave_bits(bits: Sequence[int], cols: int) -> List[int]:
    """Inverse of ``interleave_bits``."""
    if cols <= 1 or len(bits) <= cols or len(bits) % cols != 0:
        return list(bits)
    rows = len(bits) // cols
    out = [0] * len(bits)
    idx = 0
    for c in range(cols):
        for r in range(rows):
            out[r * cols + c] = bits[idx]
            idx += 1
    return out


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------


def _validate_u8(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 255:
        raise ValueError(f"{name} must be an integer in [0, 255], got {value!r}")
    return value


def _validate_frame_version(frame_version: Any) -> int:
    if isinstance(frame_version, bool) or frame_version not in (
        FRAME_VERSION,
        FRAME_VERSION_FRAGMENT,
    ):
        raise ValueError(
            f"Unsupported frame_version: {frame_version!r} "
            f"(expected {FRAME_VERSION} or {FRAME_VERSION_FRAGMENT})"
        )
    return int(frame_version)


def _validate_fragment_fields(
    *,
    msg_id: Optional[int],
    frag_idx: Optional[int],
    frag_total: Optional[int],
) -> Optional[Tuple[int, int, int]]:
    provided = [v is not None for v in (msg_id, frag_idx, frag_total)]
    if not any(provided):
        return None
    if not all(provided):
        raise ValueError("msg_id, frag_idx, and frag_total must all be provided together")
    mid = _validate_u8(msg_id, name="msg_id")
    total = _validate_u8(frag_total, name="frag_total")
    if total < 1 or total > MAX_FRAGMENTS:
        raise ValueError(f"frag_total must be in [1, {MAX_FRAGMENTS}], got {frag_total!r}")
    idx = _validate_u8(frag_idx, name="frag_idx")
    if idx >= total:
        raise ValueError(f"frag_idx ({idx}) must be < frag_total ({total})")
    return mid, idx, total


def build_frame_bits(
    payload: bytes,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    msg_id: Optional[int] = None,
    frag_idx: Optional[int] = None,
    frag_total: Optional[int] = None,
) -> Tuple[List[int], bytes]:
    """Build FEC-encoded, interleaved header + body bit stream (excluding preamble).

    Supports both single-frame ``FRAME_VERSION = 1`` (4-byte header) and
    fragmented ``FRAME_VERSION_FRAGMENT = 2`` (7-byte header carrying
    ``msg_id``, ``frag_idx``, ``frag_total``).

    Returns (coded_bits, raw_header_plus_payload_plus_crc16).
    """
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Payload too large ({len(payload)} > {MAX_PAYLOAD_BYTES} bytes)")
    if modulation not in _MOD_TO_ID:
        raise ValueError(f"Unsupported modulation: {modulation!r}")
    if fec not in _FEC_TO_ID:
        raise ValueError(f"Unsupported FEC: {fec!r}")

    frag_fields = _validate_fragment_fields(
        msg_id=msg_id, frag_idx=frag_idx, frag_total=frag_total
    )
    if frag_fields is None:
        flags = (FRAME_VERSION << 4) | (_FEC_TO_ID[fec] << 2) | _MOD_TO_ID[modulation]
        hdr_prefix = bytes((FRAME_MAGIC, flags, len(payload)))
        header = hdr_prefix + bytes((crc8(hdr_prefix),))
    else:
        mid, f_idx, f_total = frag_fields
        flags = (
            (FRAME_VERSION_FRAGMENT << 4)
            | (_FEC_TO_ID[fec] << 2)
            | _MOD_TO_ID[modulation]
        )
        hdr_prefix = bytes((FRAME_MAGIC, flags, len(payload), mid, f_idx, f_total))
        header = hdr_prefix + bytes((crc8(hdr_prefix),))

    crc_val = crc16_ccitt(header + payload)
    body = payload + struct.pack(">H", crc_val)

    cw = _codeword_len(fec)
    header_coded = fec_encode(header, fec=fec)
    body_coded = interleave_bits(fec_encode(body, fec=fec), cw)
    return header_coded + body_coded, header + body


def fragment_payload(
    payload: bytes,
    *,
    max_fragment_bytes: int,
    msg_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Split ``payload`` (<= 255 bytes) into numbered fragment descriptors."""
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Payload too large ({len(payload)} > {MAX_PAYLOAD_BYTES} bytes)")
    if isinstance(max_fragment_bytes, bool) or not isinstance(max_fragment_bytes, int):
        raise ValueError(f"max_fragment_bytes must be a positive integer, got {max_fragment_bytes!r}")
    if max_fragment_bytes < 1:
        raise ValueError(f"max_fragment_bytes must be >= 1, got {max_fragment_bytes!r}")

    resolved_msg_id = (
        _validate_u8(msg_id, name="msg_id") if msg_id is not None else os.urandom(1)[0]
    )
    if len(payload) == 0:
        chunks = [b""]
    else:
        chunks = [
            payload[i : i + max_fragment_bytes]
            for i in range(0, len(payload), max_fragment_bytes)
        ]
    if len(chunks) > MAX_FRAGMENTS:
        raise ValueError(
            f"Fragment count ({len(chunks)}) exceeds maximum ({MAX_FRAGMENTS})"
        )
    total = len(chunks)
    return [
        {
            "msg_id": resolved_msg_id,
            "frag_idx": idx,
            "frag_total": total,
            "payload": chunk,
        }
        for idx, chunk in enumerate(chunks)
    ]


class FragmentReassembler:
    """Reassemble CRC-verified v1/v2 ultrasonic packet fragments by ``msg_id``."""

    def __init__(self, *, session_timeout_s: float = DEFAULT_RX_SESSION_TIMEOUT_S) -> None:
        timeout = _validate_finite_float(session_timeout_s, name="session_timeout_s")
        if timeout <= 0.0:
            raise ValueError(f"session_timeout_s must be > 0, got {session_timeout_s!r}")
        self.session_timeout_s = timeout
        self._sessions: Dict[int, Dict[str, Any]] = {}

    def prune_expired(self, now: Optional[float] = None) -> List[int]:
        ts = time.monotonic() if now is None else float(now)
        expired = [
            mid
            for mid, sess in self._sessions.items()
            if (ts - sess["started_at"]) >= self.session_timeout_s
        ]
        for mid in expired:
            self._sessions.pop(mid, None)
        return expired

    def active_sessions(self) -> Dict[int, Dict[str, Any]]:
        return {
            mid: {
                "msg_id": mid,
                "frag_total": sess["frag_total"],
                "fragments_received": len(sess["fragments"]),
                "received_indices": sorted(sess["fragments"].keys()),
                "started_at": sess["started_at"],
                "last_seen_at": sess["last_seen_at"],
            }
            for mid, sess in self._sessions.items()
        }

    def add_fragment(
        self,
        demod_result: Mapping[str, Any],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Ingest one demodulated frame result.

        Never emits a reassembled payload unless the frame (or every fragment in a
        multi-fragment message) passed header CRC-8 and payload CRC-16-CCITT.
        """
        ts = time.monotonic() if now is None else float(now)
        self.prune_expired(now=ts)

        if not demod_result.get("decoded") or not demod_result.get("crc_ok"):
            return {
                "complete": False,
                "accepted": False,
                "reason": str(demod_result.get("reason") or "INVALID_FRAGMENT"),
                "payload": None,
            }

        raw_payload = demod_result.get("payload")
        if not isinstance(raw_payload, (bytes, bytearray)):
            return {
                "complete": False,
                "accepted": False,
                "reason": "MISSING_PAYLOAD_BYTES",
                "payload": None,
            }
        frag_bytes = bytes(raw_payload)
        frame_version = int(demod_result.get("frame_version", FRAME_VERSION))
        corr_bits = int(demod_result.get("corrected_bits") or 0)

        if frame_version == FRAME_VERSION:
            return {
                "complete": True,
                "accepted": True,
                "fragmented": False,
                "frame_version": FRAME_VERSION,
                "msg_id": None,
                "frag_idx": 0,
                "frag_total": 1,
                "fragments_received": 1,
                "payload": frag_bytes,
                "corrected_bits": corr_bits,
                "reason": "OK",
            }

        if frame_version != FRAME_VERSION_FRAGMENT:
            return {
                "complete": False,
                "accepted": False,
                "reason": "UNSUPPORTED_FRAME_VERSION",
                "payload": None,
            }

        try:
            fields = _validate_fragment_fields(
                msg_id=demod_result.get("msg_id"),
                frag_idx=demod_result.get("frag_idx"),
                frag_total=demod_result.get("frag_total"),
            )
        except ValueError:
            return {
                "complete": False,
                "accepted": False,
                "reason": "INVALID_FRAGMENT_HEADER",
                "payload": None,
            }
        assert fields is not None
        mid, f_idx, f_total = fields

        sess = self._sessions.get(mid)
        if sess is None or sess["frag_total"] != f_total:
            sess = {
                "msg_id": mid,
                "frag_total": f_total,
                "fragments": {},
                "started_at": ts,
                "last_seen_at": ts,
                "corrected_bits": 0,
            }
            self._sessions[mid] = sess

        if f_idx not in sess["fragments"]:
            sess["fragments"][f_idx] = frag_bytes
            sess["corrected_bits"] += corr_bits
        sess["last_seen_at"] = ts

        received_count = len(sess["fragments"])
        if received_count == f_total:
            reassembled = b"".join(sess["fragments"][i] for i in range(f_total))
            total_corr = sess["corrected_bits"]
            self._sessions.pop(mid, None)
            if len(reassembled) > MAX_PAYLOAD_BYTES:
                return {
                    "complete": False,
                    "accepted": False,
                    "fragmented": True,
                    "frame_version": FRAME_VERSION_FRAGMENT,
                    "msg_id": mid,
                    "frag_idx": f_idx,
                    "frag_total": f_total,
                    "fragments_received": received_count,
                    "payload": None,
                    "reason": "REASSEMBLED_PAYLOAD_TOO_LARGE",
                }
            return {
                "complete": True,
                "accepted": True,
                "fragmented": True,
                "frame_version": FRAME_VERSION_FRAGMENT,
                "msg_id": mid,
                "frag_idx": f_idx,
                "frag_total": f_total,
                "fragments_received": received_count,
                "payload": reassembled,
                "corrected_bits": total_corr,
                "reason": "OK",
            }

        return {
            "complete": False,
            "accepted": True,
            "fragmented": True,
            "frame_version": FRAME_VERSION_FRAGMENT,
            "msg_id": mid,
            "frag_idx": f_idx,
            "frag_total": f_total,
            "fragments_received": received_count,
            "payload": None,
            "corrected_bits": sess["corrected_bits"],
            "reason": "FRAGMENT_PENDING",
        }


def measure_ber(expected: bytes, received: bytes) -> Dict[str, Any]:
    """Compute bit errors and BER between expected and received byte payloads."""
    exp_bits = bytes_to_bits(expected)
    rx_bits = bytes_to_bits(received)
    total = max(len(exp_bits), len(rx_bits))
    if total == 0:
        return {"bit_errors": 0, "total_bits": 0, "ber": 0.0}
    min_len = min(len(exp_bits), len(rx_bits))
    errors = sum(1 for i in range(min_len) if exp_bits[i] != rx_bits[i])
    errors += abs(len(exp_bits) - len(rx_bits))
    return {
        "bit_errors": errors,
        "total_bits": total,
        "ber": errors / float(total),
    }


# ---------------------------------------------------------------------------
# Carrier validation & Stage 1 report loading
# ---------------------------------------------------------------------------


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token!r}")


def _validate_samples_per_symbol(samples_per_symbol: Any) -> int:
    """Validate an explicit ``samples_per_symbol`` integer (>= 2, non-boolean)."""
    if isinstance(samples_per_symbol, bool) or not isinstance(samples_per_symbol, int):
        raise ValueError(
            f"samples_per_symbol must be an integer >= {MIN_SAMPLES_PER_SYMBOL}, "
            f"got {samples_per_symbol!r}"
        )
    if samples_per_symbol < MIN_SAMPLES_PER_SYMBOL:
        raise ValueError(
            f"samples_per_symbol must be >= {MIN_SAMPLES_PER_SYMBOL}, "
            f"got {samples_per_symbol!r}"
        )
    return samples_per_symbol


def _validate_finite_float(value: Any, *, name: str) -> float:
    """Validate a finite, non-boolean numeric value and return it as a float."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    try:
        val = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return val


def _validate_non_negative_finite(
    value: Any,
    *,
    name: str,
    max_value: Optional[float] = None,
) -> float:
    """Validate a finite, non-boolean, non-negative numeric value with optional upper bound."""
    val = _validate_finite_float(value, name=name)
    if val < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {value!r}")
    if max_value is not None and val > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value!r}")
    return val


def _read_bounded_regular_file(
    path: str,
    *,
    max_bytes: int = MAX_SWEEP_REPORT_BYTES,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Safely open and read ``path`` using parent lstat + O_NOFOLLOW + fstat + byte cap."""
    parent_dir = os.path.dirname(path) or "."
    try:
        dir_st = os.lstat(parent_dir)
    except OSError as exc:
        return (
            None,
            f"Stage 1 sweep report parent directory is unreadable "
            f"({type(exc).__name__}: {exc}).",
        )

    if stat.S_ISLNK(dir_st.st_mode):
        return None, f"Stage 1 sweep report parent directory is a symlink: {parent_dir}."
    if not stat.S_ISDIR(dir_st.st_mode):
        return None, f"Stage 1 sweep report parent is not a directory: {parent_dir}."

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd: Optional[int] = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"Stage 1 sweep report is not a regular file: {path}."
        if st.st_size > max_bytes:
            return (
                None,
                f"Stage 1 sweep report exceeds maximum size "
                f"({st.st_size} > {max_bytes} bytes): {path}.",
            )

        chunks: List[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(8192, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)

        if total > max_bytes:
            return (
                None,
                f"Stage 1 sweep report exceeds maximum size (> {max_bytes} bytes): {path}.",
            )
        return b"".join(chunks), None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"Stage 1 sweep report is a symlink: {path}."
        if exc.errno == errno.EISDIR:
            return None, f"Stage 1 sweep report is not a regular file: {path}."
        if exc.errno == errno.ENOTDIR:
            return None, f"Stage 1 sweep report parent is not a directory: {path}."
        return (
            None,
            f"Stage 1 sweep report is unreadable ({type(exc).__name__}: {exc}).",
        )
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def validate_carriers(
    carriers_hz: Sequence[float],
    *,
    modulation: str = MOD_BFSK,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> Tuple[float, ...]:
    """Validate and sort carrier frequencies for BFSK (2) or 4-FSK (4)."""
    expected_n = 2 if modulation == MOD_BFSK else 4 if modulation == MOD_4FSK else 0
    if expected_n == 0:
        raise ValueError(f"Unsupported modulation: {modulation!r}")
    parsed: List[float] = []
    for f in carriers_hz:
        if isinstance(f, bool):
            raise ValueError(f"Carrier frequency must be a finite number, got {f!r}")
        val = float(f)
        if not math.isfinite(val):
            raise ValueError(f"Carrier frequency must be a finite number, got {f!r}")
        parsed.append(val)
    sorted_c = tuple(sorted(parsed))
    if len(sorted_c) != expected_n:
        raise ValueError(
            f"{modulation} requires {expected_n} carriers, got {len(sorted_c)}"
        )
    nyquist = sample_rate / 2.0
    for f in sorted_c:
        if f < PASSBAND_MIN_HZ or f > PASSBAND_MAX_HZ:
            raise ValueError(
                f"Carrier {f} Hz outside ultrasonic passband [{PASSBAND_MIN_HZ}, {PASSBAND_MAX_HZ}] Hz"
            )
        if f >= nyquist - 500.0:
            raise ValueError(f"Carrier {f} Hz too close to Nyquist ({nyquist} Hz)")
    for i in range(len(sorted_c) - 1):
        if sorted_c[i + 1] - sorted_c[i] < 250.0:
            raise ValueError(f"Carriers too close: {sorted_c[i]} and {sorted_c[i + 1]} Hz")
    return sorted_c


def _format_usable_rates_hint(usable_rates: Sequence[int]) -> str:
    if usable_rates:
        return f"usable rate(s): {', '.join(f'{int(r)} Hz' for r in usable_rates)}"
    return "no usable rates in sweep report"


def load_profile_from_sweep_report(
    report_path: Optional[str] = None,
    *,
    modulation: str = MOD_BFSK,
    sample_rate: Optional[int] = None,
) -> Dict[str, Any]:
    """Load validated (carriers_hz, sample_rate_hz) from a Stage 1 sweep report.

    - When no report path exists on disk, returns default carriers with ``sample_rate``
      or ``DEFAULT_SAMPLE_RATE`` (48000 Hz).
    - When a report path exists on disk (``os.path.lexists``), fails closed
      (``usable=False``) on non-regular files, read/decode/JSON errors, non-object JSON,
      non-mapping ``passband``/``per_rate`` fields, or invalid
      ``recommended_sample_rate_hz`` values.
    - When a valid report exists and ``sample_rate`` is ``None``, adopts
      ``passband["recommended_sample_rate_hz"]`` (or ``DEFAULT_SAMPLE_RATE`` for legacy
      reports without ``per_rate`` metadata, or when ``per_rate`` marks
      ``DEFAULT_SAMPLE_RATE`` usable) and validates the recommended carriers.
    - When a valid report exists and ``sample_rate`` is explicitly provided, loads
      carriers from ``passband["per_rate"][str(sample_rate)]`` and marks ``usable=False``
      if that rate is unusable in the report.
    """
    defaults = DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS
    path = report_path or DEFAULT_SWEEP_REPORT_PATH
    req_rate: Optional[int] = int(sample_rate) if sample_rate is not None else None
    fallback_rate = req_rate if req_rate is not None else DEFAULT_SAMPLE_RATE

    def _unusable(
        detail: str,
        *,
        source: str = "sweep_report",
        rate_hz: Optional[int] = req_rate,
        usable_rates_hz: Sequence[int] = (),
    ) -> Dict[str, Any]:
        return {
            "usable": False,
            "source": source,
            "report_path": path,
            "sample_rate_hz": rate_hz,
            "carriers_hz": (),
            "usable_rates_hz": list(usable_rates_hz),
            "detail": detail,
        }

    if not path or not os.path.lexists(path):
        return {
            "usable": True,
            "source": "default",
            "report_path": path,
            "sample_rate_hz": fallback_rate,
            "carriers_hz": defaults,
            "usable_rates_hz": [],
            "detail": None,
        }

    raw_bytes, read_err = _read_bounded_regular_file(path)
    if read_err is not None or raw_bytes is None:
        return _unusable(read_err or f"Stage 1 sweep report is unreadable: {path}.")

    try:
        data = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return _unusable(
            f"Stage 1 sweep report is unreadable or corrupt ({type(exc).__name__}: {exc})."
        )

    if not isinstance(data, Mapping):
        return _unusable(
            f"Stage 1 sweep report top-level JSON must be an object, got {type(data).__name__}."
        )

    if "passband" in data:
        passband = data["passband"]
        if not isinstance(passband, Mapping):
            return _unusable(
                f"Stage 1 sweep report 'passband' field must be an object, got {type(passband).__name__}."
            )
    else:
        passband = {}

    if "per_rate" in passband:
        raw_per_rate = passband["per_rate"]
        if not isinstance(raw_per_rate, Mapping):
            return _unusable(
                f"Stage 1 sweep report 'passband.per_rate' field must be an object, got {type(raw_per_rate).__name__}."
            )
        per_rate: Mapping[str, Any] = raw_per_rate
    else:
        per_rate = {}

    usable_rate_set = set()
    for rate_str, entry in per_rate.items():
        if isinstance(entry, Mapping) and entry.get("usable"):
            r_val = entry.get("rate_hz", rate_str)
            if isinstance(r_val, bool):
                continue
            try:
                r_int = int(r_val)
            except (TypeError, ValueError):
                continue
            if r_int > 0:
                usable_rate_set.add(r_int)

    rec_rate_raw = passband.get("recommended_sample_rate_hz")
    rec_rate: Optional[int] = None
    if rec_rate_raw is not None:
        if (
            isinstance(rec_rate_raw, bool)
            or not isinstance(rec_rate_raw, int)
            or rec_rate_raw <= 0
        ):
            usable_rates = sorted(usable_rate_set)
            return _unusable(
                f"Stage 1 sweep report has invalid recommended_sample_rate_hz "
                f"({rec_rate_raw!r}; {_format_usable_rates_hint(usable_rates)}).",
                usable_rates_hz=usable_rates,
            )
        rec_rate = rec_rate_raw
    if passband.get("usable") and rec_rate is not None:
        usable_rate_set.add(rec_rate)
    usable_rates = sorted(usable_rate_set)

    key = "recommended_bfsk_hz" if modulation == MOD_BFSK else "recommended_4fsk_hz"

    if req_rate is None:
        if not passband.get("usable"):
            return _unusable(
                f"Stage 1 sweep report marks HF passband unusable "
                f"({_format_usable_rates_hint(usable_rates)}).",
                rate_hz=None,
                usable_rates_hz=usable_rates,
            )
        if rec_rate is not None:
            resolved_rate = rec_rate
            rec_carriers = passband.get(key) or []
        else:
            resolved_rate = DEFAULT_SAMPLE_RATE
            if per_rate:
                default_entry = per_rate.get(str(DEFAULT_SAMPLE_RATE))
                if not isinstance(default_entry, Mapping) or not default_entry.get("usable"):
                    return _unusable(
                        f"Stage 1 sweep report omits recommended_sample_rate_hz and default rate "
                        f"{DEFAULT_SAMPLE_RATE} Hz is not usable in per_rate "
                        f"({_format_usable_rates_hint(usable_rates)}).",
                        rate_hz=None,
                        usable_rates_hz=usable_rates,
                    )
                rec_carriers = default_entry.get(key) or passband.get(key) or []
            else:
                rec_carriers = passband.get(key) or []
        try:
            validated = validate_carriers(
                rec_carriers, modulation=modulation, sample_rate=resolved_rate
            )
        except (TypeError, ValueError) as exc:
            return _unusable(
                f"Stage 1 sweep report has no usable {modulation} carriers at "
                f"{resolved_rate} Hz ({exc}).",
                rate_hz=resolved_rate,
                usable_rates_hz=usable_rates,
            )
        return {
            "usable": True,
            "source": "sweep_report",
            "report_path": path,
            "sample_rate_hz": resolved_rate,
            "carriers_hz": validated,
            "usable_rates_hz": usable_rates,
            "detail": None,
        }

    rate_key = str(req_rate)
    if rate_key in per_rate:
        rate_entry = per_rate[rate_key]
        if not isinstance(rate_entry, Mapping):
            return _unusable(
                f"Stage 1 sweep report 'passband.per_rate[{rate_key!r}]' must be an object, "
                f"got {type(rate_entry).__name__} ({_format_usable_rates_hint(usable_rates)}).",
                source="sweep_report_per_rate",
                rate_hz=req_rate,
                usable_rates_hz=usable_rates,
            )
        if not rate_entry.get("usable"):
            return _unusable(
                f"Requested sample rate {req_rate} Hz is marked unusable in sweep report "
                f"({_format_usable_rates_hint(usable_rates)}).",
                source="sweep_report_per_rate",
                rate_hz=req_rate,
                usable_rates_hz=usable_rates,
            )
        rec_carriers = rate_entry.get(key) or []
        try:
            validated = validate_carriers(
                rec_carriers, modulation=modulation, sample_rate=req_rate
            )
        except (TypeError, ValueError) as exc:
            return _unusable(
                f"Stage 1 sweep report has no usable {modulation} carriers at "
                f"{req_rate} Hz ({exc}).",
                source="sweep_report_per_rate",
                rate_hz=req_rate,
                usable_rates_hz=usable_rates,
            )
        return {
            "usable": True,
            "source": "sweep_report_per_rate",
            "report_path": path,
            "sample_rate_hz": req_rate,
            "carriers_hz": validated,
            "usable_rates_hz": usable_rates,
            "detail": None,
        }

    if per_rate or rec_rate is not None:
        if passband.get("usable") and rec_rate == req_rate:
            rec_carriers = passband.get(key) or []
            try:
                validated = validate_carriers(
                    rec_carriers, modulation=modulation, sample_rate=req_rate
                )
            except (TypeError, ValueError) as exc:
                return _unusable(
                    f"Stage 1 sweep report has no usable {modulation} carriers at "
                    f"{req_rate} Hz ({exc}).",
                    source="sweep_report",
                    rate_hz=req_rate,
                    usable_rates_hz=usable_rates,
                )
            return {
                "usable": True,
                "source": "sweep_report",
                "report_path": path,
                "sample_rate_hz": req_rate,
                "carriers_hz": validated,
                "usable_rates_hz": usable_rates,
                "detail": None,
            }
        return _unusable(
            f"Requested sample rate {req_rate} Hz is not usable in sweep report "
            f"({_format_usable_rates_hint(usable_rates)}).",
            source="sweep_report_per_rate",
            rate_hz=req_rate,
            usable_rates_hz=usable_rates,
        )

    # Legacy sweep report without per_rate or recommended_sample_rate_hz metadata
    if not passband.get("usable"):
        return _unusable(
            "Stage 1 sweep report marks HF passband unusable.",
            source="sweep_report",
            rate_hz=req_rate,
            usable_rates_hz=usable_rates,
        )
    rec_carriers = passband.get(key) or []
    try:
        validated = validate_carriers(
            rec_carriers, modulation=modulation, sample_rate=req_rate
        )
    except (TypeError, ValueError) as exc:
        return _unusable(
            f"Stage 1 sweep report has no usable {modulation} carriers at "
            f"{req_rate} Hz ({exc}).",
            source="sweep_report",
            rate_hz=req_rate,
            usable_rates_hz=usable_rates,
        )
    return {
        "usable": True,
        "source": "sweep_report",
        "report_path": path,
        "sample_rate_hz": req_rate,
        "carriers_hz": validated,
        "usable_rates_hz": usable_rates,
        "detail": None,
    }


def load_carriers_from_sweep_report(
    report_path: Optional[str] = None,
    *,
    modulation: str = MOD_BFSK,
    sample_rate: Optional[int] = None,
) -> Tuple[float, ...]:
    """Load highest-SNR passband carriers from a Stage 1 sweep JSON report if usable."""
    defaults = DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS
    profile = load_profile_from_sweep_report(
        report_path, modulation=modulation, sample_rate=sample_rate
    )
    if not profile.get("usable"):
        return defaults
    carriers = profile.get("carriers_hz")
    return tuple(carriers) if carriers else defaults


def _resolve_stage2_profile(
    *,
    modulation: str,
    carriers_hz: Optional[Sequence[float]],
    sweep_report_path: Optional[str],
    sample_rate: Optional[int],
) -> Tuple[Optional[int], Optional[Tuple[float, ...]], Optional[Dict[str, Any]]]:
    """Resolve coupled (sample_rate, validated_carriers) for Stage 2 TX/RX.

    Returns ``(resolved_rate, validated_carriers, error_extra)``. When ``error_extra`` is
    non-None, the caller must emit ``STANDBY_HF_UNUSABLE`` before spawning audio tools.
    """
    if carriers_hz is not None:
        if sample_rate is not None:
            resolved_rate = int(sample_rate)
        else:
            profile = load_profile_from_sweep_report(
                sweep_report_path, modulation=modulation, sample_rate=None
            )
            resolved_rate = (
                int(profile["sample_rate_hz"])
                if profile.get("usable") and profile.get("sample_rate_hz") is not None
                else DEFAULT_SAMPLE_RATE
            )
        validated = validate_carriers(
            carriers_hz, modulation=modulation, sample_rate=resolved_rate
        )
        return resolved_rate, validated, None

    profile = load_profile_from_sweep_report(
        sweep_report_path, modulation=modulation, sample_rate=sample_rate
    )
    if not profile.get("usable"):
        return (
            None,
            None,
            {
                "detail": profile.get("detail") or "HF passband unusable in Stage 1 sweep report.",
                "requested_sample_rate_hz": (
                    int(sample_rate) if sample_rate is not None else None
                ),
                "usable_sample_rates_hz": list(profile.get("usable_rates_hz") or []),
                "sweep_report_path": profile.get("report_path"),
            },
        )
    resolved_rate = int(profile["sample_rate_hz"])
    validated = validate_carriers(
        profile["carriers_hz"], modulation=modulation, sample_rate=resolved_rate
    )
    return resolved_rate, validated, None


def default_samples_per_symbol(
    carriers_hz: Sequence[float],
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> int:
    """Choose symbol length putting the Hann-window first spectral null on adjacent carriers."""
    sorted_c = sorted(float(f) for f in carriers_hz)
    min_spacing = min(sorted_c[i + 1] - sorted_c[i] for i in range(len(sorted_c) - 1))
    # Hann window first null is at 2 * fs / N -> N = 2 * fs / min_spacing
    n = int(round(2.0 * float(sample_rate) / float(min_spacing)))
    # Align to multiple of 4 for clean quarter-symbol coarse search
    n = max(64, (n // 4) * 4)
    return n


# ---------------------------------------------------------------------------
# Non-Coherent BFSK / 4-FSK Modulator
# ---------------------------------------------------------------------------


def _bits_to_symbols(bits: Sequence[int], bits_per_symbol: int) -> List[int]:
    if bits_per_symbol == 1:
        return [b & 1 for b in bits]
    symbols: List[int] = []
    padded = list(bits)
    rem = len(padded) % bits_per_symbol
    if rem:
        padded.extend([0] * (bits_per_symbol - rem))
    for i in range(0, len(padded), bits_per_symbol):
        val = 0
        for j in range(bits_per_symbol):
            val = (val << 1) | (padded[i + j] & 1)
        symbols.append(val)
    return symbols


def _symbols_to_bits(symbols: Sequence[int], bits_per_symbol: int) -> List[int]:
    if bits_per_symbol == 1:
        return [s & 1 for s in symbols]
    bits: List[int] = []
    for s in symbols:
        for shift in range(bits_per_symbol - 1, -1, -1):
            bits.append((s >> shift) & 1)
    return bits


def estimate_packet_duration_s(
    payload_len: int,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    samples_per_symbol: Optional[int] = None,
    lead_silence_s: float = 0.02,
    tail_silence_s: float = 0.02,
    frame_version: int = FRAME_VERSION,
) -> float:
    """Estimate modulated burst duration in seconds without synthesizing PCM samples."""
    if isinstance(payload_len, bool) or not isinstance(payload_len, int) or payload_len < 0:
        raise ValueError(f"Invalid payload length: {payload_len!r}")
    if modulation not in _MOD_TO_ID:
        raise ValueError(f"Unsupported modulation: {modulation!r}")
    if fec not in _FEC_TO_ID:
        raise ValueError(f"Unsupported FEC: {fec!r}")
    ver = _validate_frame_version(frame_version)

    raw_carriers = (
        carriers_hz
        if carriers_hz is not None
        else (DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS)
    )
    carriers = validate_carriers(raw_carriers, modulation=modulation, sample_rate=sample_rate)
    bps = 1 if modulation == MOD_BFSK else 2
    n_sym = (
        _validate_samples_per_symbol(samples_per_symbol)
        if samples_per_symbol is not None
        else default_samples_per_symbol(carriers, sample_rate)
    )
    lead_s = _validate_non_negative_finite(lead_silence_s, name="lead_silence_s")
    tail_s = _validate_non_negative_finite(tail_silence_s, name="tail_silence_s")
    lead_samples_f = float(sample_rate) * lead_s
    tail_samples_f = float(sample_rate) * tail_s
    if not math.isfinite(lead_samples_f):
        raise ValueError(f"lead_silence_s overflows sample count: {lead_silence_s!r}")
    if not math.isfinite(tail_samples_f):
        raise ValueError(f"tail_silence_s overflows sample count: {tail_silence_s!r}")
    bits_per_byte = 14 if fec == FEC_HAMMING74 else 24
    hdr_bytes = HEADER_BYTES if ver == FRAME_VERSION else FRAGMENT_HEADER_BYTES
    # Header (4 or 7 bytes) + payload + CRC-16 (2 bytes)
    total_coded_bits = (hdr_bytes + int(payload_len) + 2) * bits_per_byte
    data_symbols = (total_coded_bits + bps - 1) // bps
    total_symbols = len(BARKER_13) + data_symbols
    lead_n = max(0, int(round(lead_samples_f)))
    tail_n = max(0, int(round(tail_samples_f)))
    total_samples = lead_n + total_symbols * n_sym + tail_n
    return total_samples / float(sample_rate)


def max_payload_bytes_for_window(
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    window_s: float = MAX_WINDOW_S,
    samples_per_symbol: Optional[int] = None,
    lead_silence_s: float = 0.02,
    tail_silence_s: float = 0.02,
    frame_version: int = FRAME_VERSION,
) -> int:
    """Return the exact maximum payload length (0..MAX_PAYLOAD_BYTES) fitting within ``window_s``."""
    if modulation not in _MOD_TO_ID:
        raise ValueError(f"Unsupported modulation: {modulation!r}")
    if fec not in _FEC_TO_ID:
        raise ValueError(f"Unsupported FEC: {fec!r}")
    ver = _validate_frame_version(frame_version)

    raw_carriers = (
        carriers_hz
        if carriers_hz is not None
        else (DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS)
    )
    carriers = validate_carriers(raw_carriers, modulation=modulation, sample_rate=sample_rate)
    n_sym = (
        _validate_samples_per_symbol(samples_per_symbol)
        if samples_per_symbol is not None
        else default_samples_per_symbol(carriers, sample_rate)
    )
    budget_s = _validate_finite_float(window_s, name="window_s")
    lead_s = _validate_non_negative_finite(lead_silence_s, name="lead_silence_s")
    tail_s = _validate_non_negative_finite(tail_silence_s, name="tail_silence_s")
    if (
        estimate_packet_duration_s(
            0,
            modulation=modulation,
            fec=fec,
            carriers_hz=carriers,
            sample_rate=sample_rate,
            samples_per_symbol=n_sym,
            lead_silence_s=lead_s,
            tail_silence_s=tail_s,
            frame_version=ver,
        )
        > budget_s
    ):
        return 0

    lo, hi = 0, MAX_PAYLOAD_BYTES
    while lo < hi:
        mid = (lo + hi + 1) // 2
        dur = estimate_packet_duration_s(
            mid,
            modulation=modulation,
            fec=fec,
            carriers_hz=carriers,
            sample_rate=sample_rate,
            samples_per_symbol=n_sym,
            lead_silence_s=lead_s,
            tail_silence_s=tail_s,
            frame_version=ver,
        )
        if dur <= budget_s:
            lo = mid
        else:
            hi = mid - 1
    return lo


def modulate_packet(
    payload: bytes,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    samples_per_symbol: Optional[int] = None,
    amplitude: float = DEFAULT_AMPLITUDE,
    lead_silence_s: float = 0.02,
    tail_silence_s: float = 0.02,
    msg_id: Optional[int] = None,
    frag_idx: Optional[int] = None,
    frag_total: Optional[int] = None,
) -> Dict[str, Any]:
    """Modulate payload bytes into normalized float PCM samples [-1.0, 1.0]."""
    raw_carriers = (
        carriers_hz
        if carriers_hz is not None
        else (DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS)
    )
    carriers = validate_carriers(raw_carriers, modulation=modulation, sample_rate=sample_rate)
    bps = 1 if modulation == MOD_BFSK else 2
    n_sym = (
        _validate_samples_per_symbol(samples_per_symbol)
        if samples_per_symbol is not None
        else default_samples_per_symbol(carriers, sample_rate)
    )
    amp_val = _validate_finite_float(amplitude, name="amplitude")
    amp = max(0.05, min(0.95, amp_val))
    lead_s = _validate_non_negative_finite(lead_silence_s, name="lead_silence_s")
    tail_s = _validate_non_negative_finite(tail_silence_s, name="tail_silence_s")
    lead_samples_f = float(sample_rate) * lead_s
    tail_samples_f = float(sample_rate) * tail_s
    if not math.isfinite(lead_samples_f):
        raise ValueError(f"lead_silence_s overflows sample count: {lead_silence_s!r}")
    if not math.isfinite(tail_samples_f):
        raise ValueError(f"tail_silence_s overflows sample count: {tail_silence_s!r}")

    frag_fields = _validate_fragment_fields(
        msg_id=msg_id, frag_idx=frag_idx, frag_total=frag_total
    )
    coded_bits, _raw_frame = build_frame_bits(
        payload,
        modulation=modulation,
        fec=fec,
        msg_id=msg_id,
        frag_idx=frag_idx,
        frag_total=frag_total,
    )
    data_symbols = _bits_to_symbols(coded_bits, bps)

    # Map Barker-13 preamble chips to lowest (-1) and highest (+1) carriers
    preamble_freqs = [carriers[-1] if chip > 0 else carriers[0] for chip in BARKER_13]
    data_freqs = [carriers[sym] for sym in data_symbols]
    all_freqs = preamble_freqs + data_freqs

    # Raised-cosine edge taper (10% on each side) to prevent click/splatter
    ramp = min(n_sym // 2, max(2, n_sym // 10))
    env = [1.0] * n_sym
    for i in range(ramp):
        w = 0.5 * (1.0 - math.cos(math.pi * (i + 1) / float(ramp + 1)))
        env[i] = w
        env[n_sym - 1 - i] = w

    lead_n = max(0, int(round(lead_samples_f)))
    tail_n = max(0, int(round(tail_samples_f)))

    samples: List[float] = [0.0] * lead_n
    phase = 0.0
    two_pi_over_fs = 2.0 * math.pi / float(sample_rate)
    for freq in all_freqs:
        step = two_pi_over_fs * freq
        for i in range(n_sym):
            samples.append(amp * env[i] * math.sin(phase))
            phase += step
            if phase >= 2.0 * math.pi:
                phase -= 2.0 * math.pi
    samples.extend([0.0] * tail_n)

    return {
        "samples": samples,
        "sample_rate": int(sample_rate),
        "modulation": modulation,
        "fec": fec,
        "carriers_hz": list(carriers),
        "samples_per_symbol": n_sym,
        "symbol_rate_hz": round(float(sample_rate) / float(n_sym), 2),
        "total_symbols": len(all_freqs),
        "duration_s": round(len(samples) / float(sample_rate), 4),
        "payload_len": len(payload),
        "frame_version": FRAME_VERSION_FRAGMENT if frag_fields is not None else FRAME_VERSION,
        "msg_id": frag_fields[0] if frag_fields is not None else None,
        "frag_idx": frag_fields[1] if frag_fields is not None else 0,
        "frag_total": frag_fields[2] if frag_fields is not None else 1,
    }


def modulate_fragmented_packet(
    payload: bytes,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    window_s: float = MAX_WINDOW_S,
    samples_per_symbol: Optional[int] = None,
    amplitude: float = DEFAULT_AMPLITUDE,
    lead_silence_s: float = 0.02,
    tail_silence_s: float = 0.02,
    msg_id: Optional[int] = None,
    force_fragment: bool = False,
) -> Dict[str, Any]:
    """Modulate ``payload`` into one v1 burst or multiple v2 bursts each <= ``window_s``."""
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Payload too large ({len(payload)} > {MAX_PAYLOAD_BYTES} bytes)")
    budget_s = _validate_finite_float(window_s, name="window_s")
    if budget_s <= 0.0:
        raise ValueError(f"window_s must be > 0, got {window_s!r}")

    max_single = max_payload_bytes_for_window(
        modulation=modulation,
        fec=fec,
        carriers_hz=carriers_hz,
        sample_rate=sample_rate,
        window_s=budget_s,
        samples_per_symbol=samples_per_symbol,
        lead_silence_s=lead_silence_s,
        tail_silence_s=tail_silence_s,
        frame_version=FRAME_VERSION,
    )
    single_dur = estimate_packet_duration_s(
        len(payload),
        modulation=modulation,
        fec=fec,
        carriers_hz=carriers_hz,
        sample_rate=sample_rate,
        samples_per_symbol=samples_per_symbol,
        lead_silence_s=lead_silence_s,
        tail_silence_s=tail_silence_s,
        frame_version=FRAME_VERSION,
    )
    if not force_fragment and len(payload) <= max_single and single_dur <= budget_s:
        single = modulate_packet(
            payload,
            modulation=modulation,
            fec=fec,
            carriers_hz=carriers_hz,
            sample_rate=sample_rate,
            samples_per_symbol=samples_per_symbol,
            amplitude=amplitude,
            lead_silence_s=lead_silence_s,
            tail_silence_s=tail_silence_s,
        )
        return {
            "fragmented": False,
            "frame_version": FRAME_VERSION,
            "msg_id": None,
            "frag_total": 1,
            "max_fragment_bytes": max_single,
            "max_burst_duration_s": single["duration_s"],
            "total_duration_s": single["duration_s"],
            "payload_len": len(payload),
            "sample_rate": single["sample_rate"],
            "carriers_hz": single["carriers_hz"],
            "modulation": modulation,
            "fec": fec,
            "fragments": [single],
        }

    max_frag = max_payload_bytes_for_window(
        modulation=modulation,
        fec=fec,
        carriers_hz=carriers_hz,
        sample_rate=sample_rate,
        window_s=budget_s,
        samples_per_symbol=samples_per_symbol,
        lead_silence_s=lead_silence_s,
        tail_silence_s=tail_silence_s,
        frame_version=FRAME_VERSION_FRAGMENT,
    )
    if max_frag < 1:
        raise ValueError(
            f"Cannot fit even a 1-byte v2 fragment within window_s={budget_s:.2f}s "
            f"(modulation={modulation}, fec={fec}, sample_rate={sample_rate})"
        )
    descriptors = fragment_payload(payload, max_fragment_bytes=max_frag, msg_id=msg_id)
    mods: List[Dict[str, Any]] = []
    for desc in descriptors:
        mods.append(
            modulate_packet(
                desc["payload"],
                modulation=modulation,
                fec=fec,
                carriers_hz=carriers_hz,
                sample_rate=sample_rate,
                samples_per_symbol=samples_per_symbol,
                amplitude=amplitude,
                lead_silence_s=lead_silence_s,
                tail_silence_s=tail_silence_s,
                msg_id=desc["msg_id"],
                frag_idx=desc["frag_idx"],
                frag_total=desc["frag_total"],
            )
        )
    return {
        "fragmented": True,
        "frame_version": FRAME_VERSION_FRAGMENT,
        "msg_id": descriptors[0]["msg_id"],
        "frag_total": len(mods),
        "max_fragment_bytes": max_frag,
        "max_burst_duration_s": max(m["duration_s"] for m in mods),
        "total_duration_s": round(sum(m["duration_s"] for m in mods), 4),
        "payload_len": len(payload),
        "sample_rate": mods[0]["sample_rate"],
        "carriers_hz": mods[0]["carriers_hz"],
        "modulation": modulation,
        "fec": fec,
        "fragments": mods,
    }


def write_pcm16_wav(wav_path: str, samples: Sequence[float], sample_rate: int) -> str:
    """Write normalized float samples [-1.0, 1.0] atomically to a mono 16-bit PCM WAV file."""
    ints: List[int] = []
    for idx, s in enumerate(samples):
        if isinstance(s, bool):
            raise ValueError(f"PCM16 sample at index {idx} must be a finite number, got {s!r}")
        val = float(s)
        if not math.isfinite(val):
            raise ValueError(f"PCM16 sample at index {idx} must be a finite number, got {s!r}")
        ints.append(int(round(max(-1.0, min(1.0, val)) * 32767.0)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(struct.pack("<%dh" % len(ints), *ints))
    atomic_write_bytes(wav_path, buf.getvalue())
    return wav_path


# ---------------------------------------------------------------------------
# Non-Coherent BFSK / 4-FSK Demodulator (Barker-13 Sync + CFO Estimation)
# ---------------------------------------------------------------------------


def _hann_window(length: int) -> List[float]:
    if length <= 1:
        return [1.0]
    denom = float(length - 1)
    return [0.5 * (1.0 - math.cos(2.0 * math.pi * i / denom)) for i in range(length)]


def _goertzel_power(
    samples: Sequence[float],
    start: int,
    length: int,
    freq_hz: float,
    sample_rate: float,
    window: Sequence[float],
) -> float:
    """Compute windowed Goertzel magnitude-squared power at ``freq_hz``."""
    omega = 2.0 * math.pi * freq_hz / sample_rate
    coeff = 2.0 * math.cos(omega)
    s1 = 0.0
    s2 = 0.0
    for i in range(length):
        s0 = samples[start + i] * window[i] + coeff * s1 - s2
        s2 = s1
        s1 = s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return power if power > 0.0 else 0.0


def _barker_score_at(
    samples: Sequence[float],
    pos: int,
    n_sym: int,
    f_lo: float,
    f_hi: float,
    sample_rate: float,
    window: Sequence[float],
) -> Tuple[float, float]:
    """Return (barker_correlation in [-1, 1], total_matched_power) at sample ``pos``."""
    if pos < 0 or pos + len(BARKER_13) * n_sym > len(samples):
        return -1.0, 0.0
    eps = 1e-12
    corr_sum = 0.0
    matched_energy = 0.0
    for idx, chip in enumerate(BARKER_13):
        st = pos + idx * n_sym
        p_hi = _goertzel_power(samples, st, n_sym, f_hi, sample_rate, window)
        p_lo = _goertzel_power(samples, st, n_sym, f_lo, sample_rate, window)
        corr_sum += chip * ((p_hi - p_lo) / (p_hi + p_lo + eps))
        matched_energy += p_hi if chip > 0 else p_lo
    return corr_sum / float(len(BARKER_13)), matched_energy


def _estimate_cfo_hz(
    samples: Sequence[float],
    pos: int,
    n_sym: int,
    f_lo: float,
    f_hi: float,
    sample_rate: float,
    window: Sequence[float],
    max_cfo_hz: float = 120.0,
) -> float:
    """Estimate carrier frequency offset (Hz) by maximizing matched preamble tone energy."""
    n_sym = _validate_samples_per_symbol(n_sym)
    cfo_limit = _validate_non_negative_finite(
        max_cfo_hz, name="max_cfo_hz", max_value=MAX_CFO_HZ_LIMIT
    )
    best_df = 0.0
    best_energy = -1.0
    # Coarse grid: 15 Hz steps
    step_coarse = 15.0
    df = -cfo_limit
    while df <= cfo_limit + 1e-6:
        _corr, energy = _barker_score_at(
            samples, pos, n_sym, f_lo + df, f_hi + df, sample_rate, window
        )
        if energy > best_energy:
            best_energy = energy
            best_df = df
        df += step_coarse

    # Fine grid: 3 Hz steps around coarse optimum
    fine_best_df = best_df
    fine_best_energy = best_energy
    for k in range(-4, 5):
        cand = best_df + k * 3.0
        _corr, energy = _barker_score_at(
            samples, pos, n_sym, f_lo + cand, f_hi + cand, sample_rate, window
        )
        if energy > fine_best_energy:
            fine_best_energy = energy
            fine_best_df = cand
    return round(fine_best_df, 2)


def _find_preamble_candidates(
    samples: Sequence[float],
    n_sym: int,
    f_lo: float,
    f_hi: float,
    sample_rate: float,
    window: Sequence[float],
    min_corr: float = 0.45,
    max_candidates: int = 5,
) -> List[Tuple[int, float]]:
    """Fast quarter-symbol sliding Barker-13 correlation returning top (pos, corr) peaks."""
    n_total = len(samples)
    pre_len = len(BARKER_13) * n_sym
    if n_total < pre_len:
        return []

    stride_div = 4
    step = max(1, n_sym // stride_div)
    actual_stride = max(1, int(round(n_sym / float(step))))
    n_steps = (n_total - n_sym) // step + 1
    if n_steps < (len(BARKER_13) - 1) * actual_stride + 1:
        return []

    eps = 1e-12
    chip_scores = [0.0] * n_steps
    chip_energies = [0.0] * n_steps
    for k in range(n_steps):
        st = k * step
        p_hi = _goertzel_power(samples, st, n_sym, f_hi, sample_rate, window)
        p_lo = _goertzel_power(samples, st, n_sym, f_lo, sample_rate, window)
        tot = p_hi + p_lo
        chip_energies[k] = tot
        chip_scores[k] = (p_hi - p_lo) / (tot + eps)

    max_e = max(chip_energies) if chip_energies else 0.0
    if max_e <= 1e-9:
        return []
    energy_gate = max_e * 0.02

    limit = n_steps - (len(BARKER_13) - 1) * actual_stride
    inv_len = 1.0 / float(len(BARKER_13))
    raw_peaks: List[Tuple[float, int]] = []
    for k in range(limit):
        # Skip silence windows
        e_sum = 0.0
        c_sum = 0.0
        for idx, chip in enumerate(BARKER_13):
            j = k + idx * actual_stride
            e_sum += chip_energies[j]
            c_sum += chip * chip_scores[j]
        if e_sum < energy_gate:
            continue
        corr = c_sum * inv_len
        if corr >= min_corr:
            raw_peaks.append((corr, k * step))

    if not raw_peaks:
        return []

    # Non-maximum suppression within +/- n_sym
    raw_peaks.sort(key=lambda x: x[0], reverse=True)
    selected: List[Tuple[int, float]] = []
    for corr, pos in raw_peaks:
        if all(abs(pos - p) > n_sym * 2 for p, _ in selected):
            # Fine-tune timing around coarse peak
            best_pos = pos
            best_corr = corr
            for delta in range(-step, step + 1, max(1, step // 4)):
                c2, _e2 = _barker_score_at(
                    samples, pos + delta, n_sym, f_lo, f_hi, sample_rate, window
                )
                if c2 > best_corr:
                    best_corr = c2
                    best_pos = pos + delta
            fine_center = best_pos
            fine_radius = max(1, step // 4)
            for delta in range(-fine_radius, fine_radius + 1):
                cand_pos = fine_center + delta
                c2, _e2 = _barker_score_at(
                    samples, cand_pos, n_sym, f_lo, f_hi, sample_rate, window
                )
                if c2 > best_corr:
                    best_corr = c2
                    best_pos = cand_pos
            selected.append((best_pos, best_corr))
            if len(selected) >= max_candidates:
                break
    return selected


def demodulate_samples(
    samples: Sequence[float],
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    samples_per_symbol: Optional[int] = None,
    max_cfo_hz: float = 120.0,
) -> Dict[str, Any]:
    """Demodulate a framed ultrasonic FSK packet from normalized PCM float samples.

    Emits ``payload`` (bytes) ONLY when header validation and CRC-16-CCITT pass.
    """
    raw_carriers = (
        carriers_hz
        if carriers_hz is not None
        else (DEFAULT_BFSK_CARRIERS if modulation == MOD_BFSK else DEFAULT_4FSK_CARRIERS)
    )
    carriers = validate_carriers(raw_carriers, modulation=modulation, sample_rate=sample_rate)
    bps = 1 if modulation == MOD_BFSK else 2
    n_sym = (
        _validate_samples_per_symbol(samples_per_symbol)
        if samples_per_symbol is not None
        else default_samples_per_symbol(carriers, sample_rate)
    )
    cfo_limit = _validate_non_negative_finite(
        max_cfo_hz, name="max_cfo_hz", max_value=MAX_CFO_HZ_LIMIT
    )
    window = _hann_window(n_sym)
    fs = float(sample_rate)

    candidates = _find_preamble_candidates(
        samples, n_sym, carriers[0], carriers[-1], fs, window
    )
    if not candidates:
        return {
            "decoded": False,
            "crc_ok": False,
            "reason": "NO_PREAMBLE_SYNC",
            "payload": None,
            "payload_len": 0,
            "corrected_bits": 0,
            "cfo_hz": None,
            "preamble_corr": 0.0,
            "modulation": modulation,
            "fec": fec,
        }

    _FAIL_RANK = {
        "TRUNCATED_HEADER": 1,
        "HEADER_MAGIC_MISMATCH": 2,
        "HEADER_CRC_FAILED": 3,
        "HEADER_FLAGS_MISMATCH": 4,
        "TRUNCATED_BODY": 5,
        "CRC16_MISMATCH": 6,
    }

    last_failure: Dict[str, Any] = {
        "decoded": False,
        "crc_ok": False,
        "reason": "HEADER_CRC_FAILED",
        "payload": None,
        "payload_len": 0,
        "corrected_bits": 0,
        "cfo_hz": None,
        "preamble_corr": round(candidates[0][1], 4),
        "modulation": modulation,
        "fec": fec,
    }
    best_fail_rank = 0

    def _record_failure(reason: str, cfo: Optional[float], corr: float, corrected: int = 0) -> None:
        nonlocal last_failure, best_fail_rank
        rank = _FAIL_RANK.get(reason, 0)
        if rank >= best_fail_rank:
            best_fail_rank = rank
            last_failure = {
                "decoded": False,
                "crc_ok": False,
                "reason": reason,
                "payload": None,
                "payload_len": 0,
                "corrected_bits": corrected,
                "cfo_hz": cfo,
                "preamble_corr": round(corr, 4),
                "modulation": modulation,
                "fec": fec,
            }

    def _demod_symbols(start_idx: int, count: int, carrier_freqs: Sequence[float]) -> List[int]:
        out_syms: List[int] = []
        for k in range(count):
            st = start_idx + k * n_sym
            best_i = 0
            best_p = -1.0
            for c_idx, f_hz in enumerate(carrier_freqs):
                p = _goertzel_power(samples, st, n_sym, f_hz, fs, window)
                if p > best_p:
                    best_p = p
                    best_i = c_idx
            out_syms.append(best_i)
        return out_syms

    cw_len = _codeword_len(fec)
    bits_per_byte = 14 if fec == FEC_HAMMING74 else 24
    hdr_coded_bits = HEADER_BYTES * bits_per_byte
    hdr_symbols = (hdr_coded_bits + bps - 1) // bps
    v2_hdr_coded_bits = FRAGMENT_HEADER_BYTES * bits_per_byte
    v2_hdr_symbols = (v2_hdr_coded_bits + bps - 1) // bps

    for pos, pre_corr in candidates:
        cfo_hz = _estimate_cfo_hz(
            samples, pos, n_sym, carriers[0], carriers[-1], fs, window, max_cfo_hz=cfo_limit
        )
        shifted = [f + cfo_hz for f in carriers]
        data_start = pos + len(BARKER_13) * n_sym

        if data_start + hdr_symbols * n_sym > len(samples):
            _record_failure("TRUNCATED_HEADER", cfo_hz, pre_corr)
            continue

        hdr_syms = _demod_symbols(data_start, hdr_symbols, shifted)
        hdr_bits = _symbols_to_bits(hdr_syms, bps)[:hdr_coded_bits]
        hdr_bytes, hdr_corr = fec_decode(hdr_bits, fec=fec)

        if len(hdr_bytes) != HEADER_BYTES or hdr_bytes[0] != FRAME_MAGIC:
            _record_failure("HEADER_MAGIC_MISMATCH", cfo_hz, pre_corr)
            continue

        flags = hdr_bytes[1]
        version = (flags >> 4) & 0x0F
        hdr_fec = _ID_TO_FEC.get((flags >> 2) & 0x03)
        hdr_mod = _ID_TO_MOD.get(flags & 0x03)

        if version == FRAME_VERSION:
            if crc8(hdr_bytes[:3]) != hdr_bytes[3]:
                _record_failure("HEADER_CRC_FAILED", cfo_hz, pre_corr)
                continue
            if hdr_fec != fec or hdr_mod != modulation:
                _record_failure("HEADER_FLAGS_MISMATCH", cfo_hz, pre_corr)
                continue
            payload_len = hdr_bytes[2]
            rx_msg_id: Optional[int] = None
            rx_frag_idx = 0
            rx_frag_total = 1
            active_hdr_symbols = hdr_symbols
        elif version == FRAME_VERSION_FRAGMENT:
            if data_start + v2_hdr_symbols * n_sym > len(samples):
                _record_failure("TRUNCATED_HEADER", cfo_hz, pre_corr)
                continue
            extra_syms = _demod_symbols(
                data_start + hdr_symbols * n_sym,
                v2_hdr_symbols - hdr_symbols,
                shifted,
            )
            v2_bits = _symbols_to_bits(hdr_syms + extra_syms, bps)[:v2_hdr_coded_bits]
            hdr_bytes, hdr_corr = fec_decode(v2_bits, fec=fec)
            if len(hdr_bytes) != FRAGMENT_HEADER_BYTES or hdr_bytes[0] != FRAME_MAGIC:
                _record_failure("HEADER_MAGIC_MISMATCH", cfo_hz, pre_corr)
                continue
            if crc8(hdr_bytes[:6]) != hdr_bytes[6]:
                _record_failure("HEADER_CRC_FAILED", cfo_hz, pre_corr)
                continue
            if hdr_fec != fec or hdr_mod != modulation:
                _record_failure("HEADER_FLAGS_MISMATCH", cfo_hz, pre_corr)
                continue
            payload_len = hdr_bytes[2]
            rx_msg_id = hdr_bytes[3]
            rx_frag_idx = hdr_bytes[4]
            rx_frag_total = hdr_bytes[5]
            if rx_frag_total < 1 or rx_frag_idx >= rx_frag_total:
                _record_failure("HEADER_FLAGS_MISMATCH", cfo_hz, pre_corr)
                continue
            active_hdr_symbols = v2_hdr_symbols
        else:
            if crc8(hdr_bytes[:3]) != hdr_bytes[3]:
                _record_failure("HEADER_CRC_FAILED", cfo_hz, pre_corr)
            else:
                _record_failure("HEADER_FLAGS_MISMATCH", cfo_hz, pre_corr)
            continue

        body_bytes_len = payload_len + 2  # payload + CRC-16
        body_coded_bits = body_bytes_len * bits_per_byte
        body_symbols = (body_coded_bits + bps - 1) // bps
        body_start = data_start + active_hdr_symbols * n_sym

        if body_start + body_symbols * n_sym > len(samples):
            _record_failure("TRUNCATED_BODY", cfo_hz, pre_corr, hdr_corr)
            continue

        body_syms = _demod_symbols(body_start, body_symbols, shifted)
        body_bits_interleaved = _symbols_to_bits(body_syms, bps)[:body_coded_bits]
        body_bits = deinterleave_bits(body_bits_interleaved, cw_len)
        body_bytes, body_corr = fec_decode(body_bits, fec=fec)

        rx_payload = body_bytes[:payload_len]
        rx_crc = struct.unpack(">H", body_bytes[payload_len : payload_len + 2])[0]
        calc_crc = crc16_ccitt(hdr_bytes + rx_payload)

        if rx_crc != calc_crc:
            _record_failure("CRC16_MISMATCH", cfo_hz, pre_corr, hdr_corr + body_corr)
            continue

        return {
            "decoded": True,
            "crc_ok": True,
            "reason": "OK",
            "payload": rx_payload,
            "payload_hex": rx_payload.hex(),
            "payload_len": len(rx_payload),
            "corrected_bits": hdr_corr + body_corr,
            "cfo_hz": cfo_hz,
            "preamble_corr": round(pre_corr, 4),
            "preamble_sample_offset": pos,
            "modulation": modulation,
            "fec": fec,
            "carriers_hz": list(carriers),
            "frame_version": version,
            "msg_id": rx_msg_id,
            "frag_idx": rx_frag_idx,
            "frag_total": rx_frag_total,
        }

    return last_failure


def demodulate_wav(
    wav_path: str,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    samples_per_symbol: Optional[int] = None,
    max_bytes: int = acoustic_probe.DEFAULT_MAX_WAV_BYTES,
    max_frames: int = acoustic_probe.DEFAULT_MAX_WAV_FRAMES,
) -> Dict[str, Any]:
    """Read a 16-bit PCM WAV file and demodulate an ultrasonic FSK packet."""
    if samples_per_symbol is not None:
        _validate_samples_per_symbol(samples_per_symbol)
    pcm = acoustic_probe.read_wav_pcm16(
        wav_path,
        max_bytes=max_bytes,
        max_frames=max_frames,
    )
    captured_rate = int(pcm["sample_rate"])
    captured_channels = int(pcm["channels"])
    if pcm["n_frames"] <= 0 or pcm["non_zero_frames"] <= 0:
        return {
            "decoded": False,
            "crc_ok": False,
            "reason": "EMPTY_AUDIO",
            "payload": None,
            "payload_len": 0,
            "corrected_bits": 0,
            "cfo_hz": None,
            "preamble_corr": 0.0,
            "modulation": modulation,
            "fec": fec,
            "sample_rate_hz": captured_rate,
            "captured_channels": captured_channels,
        }
    result = demodulate_samples(
        pcm["channel_samples"][0],
        modulation=modulation,
        fec=fec,
        carriers_hz=carriers_hz,
        sample_rate=captured_rate,
        samples_per_symbol=samples_per_symbol,
    )
    result["sample_rate_hz"] = captured_rate
    result["captured_channels"] = captured_channels
    return result


# ---------------------------------------------------------------------------
# Half-duplex Hardware TX (tinyplay) and RX (tinycap)
# ---------------------------------------------------------------------------


def _bound_window(window_s: float) -> float:
    val = _validate_finite_float(window_s, name="window_s")
    return max(MIN_WINDOW_S, min(MAX_WINDOW_S, val))


def transmit_packet(
    payload: bytes,
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sweep_report_path: Optional[str] = None,
    sample_rate: Optional[int] = None,
    window_s: float = MAX_WINDOW_S,
    amplitude: float = DEFAULT_AMPLITUDE,
    tinyplay_bin: str = TINYPLAY,
    alsa_lock: str = ALSA_LOCK,
    lock_file: Optional[str] = None,
    jsonl_path: Optional[str] = None,
    max_jsonl_bytes: int = DEFAULT_STORAGE_CAP_BYTES,
    card: int = acoustic_probe.ALSA_CARD,
    play_dev: Optional[int] = None,
    allow_fragmentation: bool = True,
    msg_id: Optional[int] = None,
    inter_fragment_gap_s: float = 0.0,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Modulate and transmit a framed ultrasonic packet in half-duplex via tinyplay.

    Payloads that fit within a single bounded window ``[1.0, 2.0] s`` are sent as a
    backward-compatible ``FRAME_VERSION = 1`` frame. Larger payloads (up to 255 bytes)
    are split into version 2 fragments (``msg_id``, ``frag_idx``, ``frag_total``),
    synthesized before acquiring ``ALSA_LOCK``, and transmitted one burst per short
    ``ALSA_LOCK`` acquisition so ``deck/talk_ptt.py`` can preempt between fragments.
    """
    resolved_lock = lock_file or str(lab_runtime_path(MODULE_NAME, "ultrasonic_modem.lock", env=env))
    resolved_jsonl = jsonl_path or str(
        lab_runtime_path(MODULE_NAME, "ultrasonic_modem.jsonl", env=env)
    )

    if not is_opt_in_enabled(env=env):
        return standby_report(
            stage="stage2_modem_tx",
            status=STANDBY,
            reason=STANDBY_OPT_IN_REQUIRED,
            detail=f"Set {ENV_OPT_IN}=1 to enable ultrasonic modem transmit.",
        )

    if not acoustic_probe.is_executable(tinyplay_bin):
        return standby_report(
            stage="stage2_modem_tx",
            status=STANDBY_NO_BINARY,
            reason=STANDBY_NO_BINARY,
            detail=f"missing executable: {tinyplay_bin}",
        )

    instance_lock = LabInstanceLock(resolved_lock)
    lock_res = instance_lock.try_acquire()
    if not lock_res.acquired:
        return standby_report(
            stage="stage2_modem_tx",
            status=STANDBY_LOCK_CONTENDED,
            reason=lock_res.reason,
            detail=f"instance lock busy: {resolved_lock}",
            extra={"lock": lock_res.to_dict()},
        )

    alsa_fh = None
    play_proc = None
    tx_wav = None
    try:
        if acoustic_probe.stop_requested():
            return standby_report(
                stage="stage2_modem_tx",
                status=STANDBY_ALSA_BUSY,
                reason=STANDBY_ALSA_BUSY,
                detail="yielded on stop signal",
            )

        win = _bound_window(window_s)
        gap_s = _validate_non_negative_finite(
            inter_fragment_gap_s, name="inter_fragment_gap_s"
        )
        if msg_id is not None:
            _validate_u8(msg_id, name="msg_id")

        resolved_rate, validated_carriers, profile_err = _resolve_stage2_profile(
            modulation=modulation,
            carriers_hz=carriers_hz,
            sweep_report_path=sweep_report_path,
            sample_rate=sample_rate,
        )
        if profile_err is not None or resolved_rate is None or validated_carriers is None:
            err_info = profile_err or {}
            return standby_report(
                stage="stage2_modem_tx",
                status=STANDBY_HF_UNUSABLE,
                reason=STANDBY_HF_UNUSABLE,
                detail=str(err_info.get("detail") or "HF passband unusable in Stage 1 sweep report."),
                extra={
                    "requested_sample_rate_hz": err_info.get("requested_sample_rate_hz"),
                    "usable_sample_rates_hz": err_info.get("usable_sample_rates_hz", []),
                    "sweep_report_path": err_info.get("sweep_report_path"),
                },
            )

        max_payload = max_payload_bytes_for_window(
            modulation=modulation,
            fec=fec,
            carriers_hz=validated_carriers,
            sample_rate=resolved_rate,
            window_s=win,
            frame_version=FRAME_VERSION,
        )
        est_duration_s = estimate_packet_duration_s(
            len(payload),
            modulation=modulation,
            fec=fec,
            carriers_hz=validated_carriers,
            sample_rate=resolved_rate,
            frame_version=FRAME_VERSION,
        )

        def _payload_too_long_error(detail: str, max_bytes: int) -> Dict[str, Any]:
            return {
                "ts": time.strftime("%FT%T%z"),
                "module": MODULE_NAME,
                "stage": "stage2_modem_tx",
                "mode": "half_duplex_tx",
                "status": "ERROR",
                "standby": False,
                "reason": "PAYLOAD_TOO_LONG",
                "detail": detail,
                "payload_len": len(payload),
                "max_payload_bytes": max_bytes,
                "modulation": modulation,
                "fec": fec,
                "carriers_hz": list(validated_carriers),
                "sample_rate_hz": int(resolved_rate),
                "duration_s": round(est_duration_s, 4),
                "max_window_s": win,
                "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
            }

        if len(payload) > MAX_PAYLOAD_BYTES:
            return _payload_too_long_error(
                f"Payload length {len(payload)} exceeds maximum {MAX_PAYLOAD_BYTES} bytes.",
                MAX_PAYLOAD_BYTES,
            )

        fragmented = False
        max_frag_payload = max_payload
        if est_duration_s <= win and len(payload) <= max_payload:
            descriptors: List[Dict[str, Any]] = [
                {
                    "msg_id": None,
                    "frag_idx": 0,
                    "frag_total": 1,
                    "payload": payload,
                }
            ]
        elif not allow_fragmentation:
            return _payload_too_long_error(
                f"Modulated burst duration {est_duration_s:.4f}s exceeds "
                f"window budget ({win:.2f}s, max_payload_bytes={max_payload}) "
                f"(payload_len={len(payload)}, modulation={modulation}, fec={fec}, "
                f"carriers_hz={list(validated_carriers)}).",
                max_payload,
            )
        else:
            max_frag_payload = max_payload_bytes_for_window(
                modulation=modulation,
                fec=fec,
                carriers_hz=validated_carriers,
                sample_rate=resolved_rate,
                window_s=win,
                frame_version=FRAME_VERSION_FRAGMENT,
            )
            if max_frag_payload < 1:
                return _payload_too_long_error(
                    f"Cannot fit a 1-byte v2 fragment within window budget ({win:.2f}s) "
                    f"(modulation={modulation}, fec={fec}, carriers_hz={list(validated_carriers)}).",
                    0,
                )
            descriptors = fragment_payload(
                payload, max_fragment_bytes=max_frag_payload, msg_id=msg_id
            )
            fragmented = True

        resolved_msg_id = descriptors[0]["msg_id"]
        frag_total = len(descriptors)
        fragment_reports: List[Dict[str, Any]] = []

        for desc in descriptors:
            if acoustic_probe.stop_requested():
                return standby_report(
                    stage="stage2_modem_tx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail="yielded on stop signal before fragment playback",
                    extra={
                        "fragmented": fragmented,
                        "msg_id": resolved_msg_id,
                        "fragments_sent": len(fragment_reports),
                        "frag_total": frag_total,
                    },
                )

            mod = modulate_packet(
                desc["payload"],
                modulation=modulation,
                fec=fec,
                carriers_hz=validated_carriers,
                sample_rate=resolved_rate,
                amplitude=amplitude,
                msg_id=desc["msg_id"] if fragmented else None,
                frag_idx=desc["frag_idx"] if fragmented else None,
                frag_total=desc["frag_total"] if fragmented else None,
            )

            fd_tx, tx_wav = tempfile.mkstemp(prefix="lab_modem_tx_", suffix=".wav")
            os.close(fd_tx)
            write_pcm16_wav(tx_wav, mod["samples"], mod["sample_rate"])

            if acoustic_probe.stop_requested():
                return standby_report(
                    stage="stage2_modem_tx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail="yielded on stop signal",
                    extra={
                        "fragmented": fragmented,
                        "msg_id": resolved_msg_id,
                        "fragments_sent": len(fragment_reports),
                        "frag_total": frag_total,
                    },
                )

            alsa_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
            if alsa_fh is None:
                return standby_report(
                    stage="stage2_modem_tx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail=f"ALSA lock held (e.g. talk_ptt.py active): {alsa_lock}",
                    extra={
                        "fragmented": fragmented,
                        "msg_id": resolved_msg_id,
                        "fragments_sent": len(fragment_reports),
                        "frag_total": frag_total,
                    },
                )

            play_cmd = [tinyplay_bin, tx_wav, "-D", str(card)]
            if play_dev is not None:
                play_cmd.extend(["-d", str(play_dev)])
            play_proc = subprocess.Popen(
                play_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

            deadline = time.monotonic() + max(2.0, mod["duration_s"] + 2.0)
            while time.monotonic() < deadline:
                if acoustic_probe.stop_requested():
                    break
                if play_proc.poll() is not None:
                    break
                time.sleep(0.02)

            rc = acoustic_probe._stop_child(play_proc, prefer_sigint=False)
            play_proc = None

            acoustic_probe.release_alsa_lock(alsa_fh)
            alsa_fh = None

            if tx_wav and os.path.exists(tx_wav):
                try:
                    os.unlink(tx_wav)
                except OSError:
                    pass
            tx_wav = None

            if acoustic_probe.stop_requested():
                return standby_report(
                    stage="stage2_modem_tx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail="yielded on stop signal during playback",
                    extra={
                        "fragmented": fragmented,
                        "msg_id": resolved_msg_id,
                        "fragments_sent": len(fragment_reports),
                        "frag_total": frag_total,
                    },
                )
            if rc != 0:
                return standby_report(
                    stage="stage2_modem_tx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=f"tinyplay exited with code {rc}",
                    extra={
                        "fragmented": fragmented,
                        "msg_id": resolved_msg_id,
                        "fragments_sent": len(fragment_reports),
                        "frag_total": frag_total,
                    },
                )

            fragment_reports.append(
                {
                    "frag_idx": desc["frag_idx"],
                    "payload_len": len(desc["payload"]),
                    "duration_s": mod["duration_s"],
                    "returncode": rc,
                }
            )

            if gap_s > 0.0 and desc["frag_idx"] + 1 < frag_total:
                gap_deadline = time.monotonic() + gap_s
                while time.monotonic() < gap_deadline:
                    if acoustic_probe.stop_requested():
                        return standby_report(
                            stage="stage2_modem_tx",
                            status=STANDBY_ALSA_BUSY,
                            reason=STANDBY_ALSA_BUSY,
                            detail="yielded on stop signal between fragments",
                            extra={
                                "fragmented": fragmented,
                                "msg_id": resolved_msg_id,
                                "fragments_sent": len(fragment_reports),
                                "frag_total": frag_total,
                            },
                        )
                    time.sleep(min(0.02, max(0.0, gap_deadline - time.monotonic())))

        total_dur_s = round(sum(f["duration_s"] for f in fragment_reports), 4)
        max_burst_s = max(f["duration_s"] for f in fragment_reports)
        result = {
            "ts": time.strftime("%FT%T%z"),
            "module": MODULE_NAME,
            "stage": "stage2_modem_tx",
            "mode": "half_duplex_tx",
            "status": "OK",
            "standby": False,
            "payload_len": len(payload),
            "max_payload_bytes": max_payload,
            "max_fragment_payload_bytes": max_frag_payload,
            "payload_hex": payload.hex(),
            "modulation": modulation,
            "fec": fec,
            "carriers_hz": list(validated_carriers),
            "sample_rate_hz": int(resolved_rate),
            "duration_s": total_dur_s,
            "max_burst_duration_s": max_burst_s,
            "window_s": win,
            "returncode": 0,
            "fragmented": fragmented,
            "frame_version": FRAME_VERSION_FRAGMENT if fragmented else FRAME_VERSION,
            "msg_id": resolved_msg_id,
            "fragments_sent": len(fragment_reports),
            "frag_total": frag_total,
            "fragments": fragment_reports,
            "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }
        if resolved_jsonl:
            RotatingJsonlWriter(
                resolved_jsonl, max_total_bytes=max_jsonl_bytes
            ).append(result)
        return result
    finally:
        acoustic_probe._stop_child(play_proc, prefer_sigint=False)
        acoustic_probe.release_alsa_lock(alsa_fh)
        alsa_fh = None
        instance_lock.release()
        if tx_wav and os.path.exists(tx_wav):
            try:
                os.unlink(tx_wav)
            except OSError:
                pass


def receive_packet(
    *,
    modulation: str = MOD_BFSK,
    fec: str = FEC_HAMMING74,
    carriers_hz: Optional[Sequence[float]] = None,
    sweep_report_path: Optional[str] = None,
    sample_rate: Optional[int] = None,
    window_s: float = DEFAULT_WINDOW_S,
    tinycap_bin: str = TINYCAP,
    alsa_lock: str = ALSA_LOCK,
    lock_file: Optional[str] = None,
    jsonl_path: Optional[str] = None,
    max_jsonl_bytes: int = DEFAULT_STORAGE_CAP_BYTES,
    card: int = acoustic_probe.ALSA_CARD,
    capture_dev: int = acoustic_probe.ALSA_CAPTURE_DEV,
    max_windows: Optional[int] = None,
    session_timeout_s: float = DEFAULT_RX_SESSION_TIMEOUT_S,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Capture bounded 1.0-2.0 s PCM window(s) via tinycap and demodulate/reassemble a packet.

    Releases ``ALSA_LOCK`` immediately after each ``tinycap`` window exits and before
    WAV parsing and demodulation execute. Supports both single-frame (v1) and
    multi-window fragmented (v2) transfers with ``msg_id`` reassembly and session timeout.
    """
    resolved_lock = lock_file or str(lab_runtime_path(MODULE_NAME, "ultrasonic_modem.lock", env=env))
    resolved_jsonl = jsonl_path or str(
        lab_runtime_path(MODULE_NAME, "ultrasonic_modem.jsonl", env=env)
    )

    if not is_opt_in_enabled(env=env):
        return standby_report(
            stage="stage2_modem_rx",
            status=STANDBY,
            reason=STANDBY_OPT_IN_REQUIRED,
            detail=f"Set {ENV_OPT_IN}=1 to enable ultrasonic modem receive.",
        )

    if not acoustic_probe.is_executable(tinycap_bin):
        return standby_report(
            stage="stage2_modem_rx",
            status=STANDBY_NO_BINARY,
            reason=STANDBY_NO_BINARY,
            detail=f"missing executable: {tinycap_bin}",
        )

    instance_lock = LabInstanceLock(resolved_lock)
    lock_res = instance_lock.try_acquire()
    if not lock_res.acquired:
        return standby_report(
            stage="stage2_modem_rx",
            status=STANDBY_LOCK_CONTENDED,
            reason=lock_res.reason,
            detail=f"instance lock busy: {resolved_lock}",
            extra={"lock": lock_res.to_dict()},
        )

    alsa_fh = None
    cap_proc = None
    cap_wav = None
    try:
        if acoustic_probe.stop_requested():
            return standby_report(
                stage="stage2_modem_rx",
                status=STANDBY_ALSA_BUSY,
                reason=STANDBY_ALSA_BUSY,
                detail="yielded on stop signal",
            )

        win = _bound_window(window_s)
        if max_windows is not None:
            if isinstance(max_windows, bool) or not isinstance(max_windows, int) or max_windows < 1:
                raise ValueError(f"max_windows must be an integer >= 1, got {max_windows!r}")
        timeout_s = _validate_finite_float(session_timeout_s, name="session_timeout_s")
        if timeout_s <= 0.0:
            raise ValueError(f"session_timeout_s must be > 0, got {session_timeout_s!r}")

        resolved_rate, validated_carriers, profile_err = _resolve_stage2_profile(
            modulation=modulation,
            carriers_hz=carriers_hz,
            sweep_report_path=sweep_report_path,
            sample_rate=sample_rate,
        )
        if profile_err is not None or resolved_rate is None or validated_carriers is None:
            err_info = profile_err or {}
            return standby_report(
                stage="stage2_modem_rx",
                status=STANDBY_HF_UNUSABLE,
                reason=STANDBY_HF_UNUSABLE,
                detail=str(err_info.get("detail") or "HF passband unusable in Stage 1 sweep report."),
                extra={
                    "requested_sample_rate_hz": err_info.get("requested_sample_rate_hz"),
                    "usable_sample_rates_hz": err_info.get("usable_sample_rates_hz", []),
                    "sweep_report_path": err_info.get("sweep_report_path"),
                },
            )
        max_payload = max_payload_bytes_for_window(
            modulation=modulation,
            fec=fec,
            carriers_hz=validated_carriers,
            sample_rate=resolved_rate,
            window_s=win,
            frame_version=FRAME_VERSION,
        )

        reassembler = FragmentReassembler(session_timeout_s=timeout_s)
        effective_max_windows = max_windows if max_windows is not None else 1
        rx_start = time.monotonic()
        windows_captured = 0
        seen_fragment_session = False
        active_msg_id: Optional[int] = None
        active_frag_total = 1
        active_fragments_received = 0
        timed_out = False
        last_demod: Dict[str, Any] = {
            "decoded": False,
            "crc_ok": False,
            "reason": "NO_PREAMBLE_SYNC",
            "corrected_bits": 0,
            "cfo_hz": None,
            "preamble_corr": 0.0,
        }
        last_captured_rate = int(resolved_rate)
        last_captured_channels = 1

        while windows_captured < effective_max_windows:
            if windows_captured > 0:
                if acoustic_probe.stop_requested():
                    return standby_report(
                        stage="stage2_modem_rx",
                        status=STANDBY_ALSA_BUSY,
                        reason=STANDBY_ALSA_BUSY,
                        detail="yielded on stop signal between capture windows",
                        extra={
                            "windows_captured": windows_captured,
                            "fragmented": seen_fragment_session,
                            "msg_id": active_msg_id,
                            "fragments_received": active_fragments_received,
                            "frag_total": active_frag_total,
                        },
                    )
                now = time.monotonic()
                expired = reassembler.prune_expired(now=now)
                if expired or (now - rx_start) >= timeout_s:
                    timed_out = True
                    break

            fd_cap, cap_wav = tempfile.mkstemp(prefix="lab_modem_rx_", suffix=".wav")
            os.close(fd_cap)

            if acoustic_probe.stop_requested():
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail="yielded on stop signal",
                    extra={
                        "windows_captured": windows_captured,
                        "fragmented": seen_fragment_session,
                        "msg_id": active_msg_id,
                        "fragments_received": active_fragments_received,
                        "frag_total": active_frag_total,
                    },
                )

            alsa_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
            if alsa_fh is None:
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail=f"ALSA lock held (e.g. talk_ptt.py active): {alsa_lock}",
                    extra={
                        "windows_captured": windows_captured,
                        "fragmented": seen_fragment_session,
                        "msg_id": active_msg_id,
                        "fragments_received": active_fragments_received,
                        "frag_total": active_frag_total,
                    },
                )

            cap_cmd = [
                tinycap_bin,
                cap_wav,
                "-D",
                str(card),
                "-d",
                str(capture_dev),
                "-c",
                "1",
                "-b",
                str(acoustic_probe.DEFAULT_BITS),
                "-r",
                str(resolved_rate),
            ]
            cap_proc = subprocess.Popen(
                cap_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

            acoustic_probe._wait_capture_ready(cap_proc, cap_wav)

            if not acoustic_probe.stop_requested() and cap_proc.poll() is None:
                deadline = time.monotonic() + win
                while time.monotonic() < deadline:
                    if acoustic_probe.stop_requested():
                        break
                    if cap_proc.poll() is not None:
                        break
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

            rc = acoustic_probe._stop_child(cap_proc, prefer_sigint=True, sigint_timeout=3.0)
            cap_proc = None

            acoustic_probe.release_alsa_lock(alsa_fh)
            alsa_fh = None
            windows_captured += 1

            if acoustic_probe.stop_requested():
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_ALSA_BUSY,
                    reason=STANDBY_ALSA_BUSY,
                    detail="yielded on stop signal during capture",
                    extra={
                        "windows_captured": windows_captured,
                        "fragmented": seen_fragment_session,
                        "msg_id": active_msg_id,
                        "fragments_received": active_fragments_received,
                        "frag_total": active_frag_total,
                    },
                )
            if rc != 0:
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=f"tinycap exited with code {rc}",
                    extra={"windows_captured": windows_captured},
                )

            pcm, wav_err = acoustic_probe.read_and_validate_wav_pcm16(
                cap_wav, expected_rate=resolved_rate, expected_channels=1
            )
            if wav_err is not None:
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=wav_err,
                    extra={
                        "sample_rate_hz": int(resolved_rate),
                        "captured_sample_rate_hz": (
                            int(pcm["sample_rate"]) if pcm is not None else None
                        ),
                        "channels": 1,
                        "captured_channels": (
                            int(pcm["channels"]) if pcm is not None else None
                        ),
                        "windows_captured": windows_captured,
                    },
                )

            try:
                demod = demodulate_wav(
                    cap_wav,
                    modulation=modulation,
                    fec=fec,
                    carriers_hz=validated_carriers,
                )
            except Exception as exc:
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=f"invalid captured wav: {exc}",
                    extra={"windows_captured": windows_captured},
                )
            finally:
                for path in (cap_wav, (cap_wav + ".ready") if cap_wav else None):
                    if path and os.path.exists(path):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                cap_wav = None

            captured_rate = demod.get("sample_rate_hz")
            if captured_rate is None or int(captured_rate) != int(resolved_rate):
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=(
                        f"captured WAV sample rate mismatch: requested {int(resolved_rate)} Hz, "
                        f"got {captured_rate} Hz"
                    ),
                    extra={
                        "sample_rate_hz": int(resolved_rate),
                        "captured_sample_rate_hz": (
                            int(captured_rate) if captured_rate is not None else None
                        ),
                        "windows_captured": windows_captured,
                    },
                )

            captured_channels = demod.get("captured_channels")
            if captured_channels is None or int(captured_channels) != 1:
                return standby_report(
                    stage="stage2_modem_rx",
                    status=STANDBY_UNSUPPORTED_RATE,
                    reason=STANDBY_UNSUPPORTED_RATE,
                    detail=(
                        f"captured WAV channel mismatch: requested 1, got {captured_channels}"
                    ),
                    extra={
                        "sample_rate_hz": int(resolved_rate),
                        "captured_sample_rate_hz": int(captured_rate),
                        "channels": 1,
                        "captured_channels": (
                            int(captured_channels) if captured_channels is not None else None
                        ),
                        "windows_captured": windows_captured,
                    },
                )

            last_demod = demod
            last_captured_rate = int(captured_rate)
            last_captured_channels = int(captured_channels)

            reasm = reassembler.add_fragment(demod)
            if reasm.get("complete") and isinstance(reasm.get("payload"), bytes):
                full_payload: bytes = reasm["payload"]
                record: Dict[str, Any] = {
                    "ts": time.strftime("%FT%T%z"),
                    "module": MODULE_NAME,
                    "stage": "stage2_modem_rx",
                    "mode": "half_duplex_rx",
                    "status": "OK",
                    "standby": False,
                    "decoded": True,
                    "crc_ok": True,
                    "reason": "OK",
                    "payload_hex": full_payload.hex(),
                    "payload_len": len(full_payload),
                    "corrected_bits": reasm["corrected_bits"],
                    "cfo_hz": demod["cfo_hz"],
                    "preamble_corr": demod["preamble_corr"],
                    "modulation": modulation,
                    "fec": fec,
                    "carriers_hz": list(validated_carriers),
                    "sample_rate_hz": int(resolved_rate),
                    "captured_sample_rate_hz": last_captured_rate,
                    "channels": 1,
                    "captured_channels": last_captured_channels,
                    "window_s": win,
                    "max_payload_bytes": max_payload,
                    "fragmented": bool(reasm["fragmented"]),
                    "frame_version": int(reasm["frame_version"]),
                    "msg_id": reasm["msg_id"],
                    "frag_total": int(reasm["frag_total"]),
                    "fragments_received": int(reasm["fragments_received"]),
                    "windows_captured": windows_captured,
                    "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
                }
                if resolved_jsonl:
                    RotatingJsonlWriter(
                        resolved_jsonl, max_total_bytes=max_jsonl_bytes
                    ).append(record)
                return record

            if reasm.get("accepted") and reasm.get("fragmented"):
                seen_fragment_session = True
                active_msg_id = reasm["msg_id"]
                active_frag_total = int(reasm["frag_total"])
                active_fragments_received = int(reasm["fragments_received"])
                if max_windows is None:
                    effective_max_windows = max(
                        effective_max_windows,
                        min(MAX_FRAGMENTS + 8, active_frag_total * 2 + 2),
                    )

        # JSON-safe failure record (never emit partial/unverified payloads)
        if timed_out:
            fail_reason = "FRAGMENT_SESSION_TIMEOUT"
        elif seen_fragment_session:
            fail_reason = "INCOMPLETE_FRAGMENTS"
        else:
            fail_reason = str(last_demod.get("reason") or "NO_PREAMBLE_SYNC")

        record = {
            "ts": time.strftime("%FT%T%z"),
            "module": MODULE_NAME,
            "stage": "stage2_modem_rx",
            "mode": "half_duplex_rx",
            "status": "NO_VALID_PACKET",
            "standby": False,
            "decoded": False,
            "crc_ok": False,
            "reason": fail_reason,
            "payload_hex": None,
            "payload_len": 0,
            "corrected_bits": last_demod.get("corrected_bits", 0),
            "cfo_hz": last_demod.get("cfo_hz"),
            "preamble_corr": last_demod.get("preamble_corr", 0.0),
            "modulation": modulation,
            "fec": fec,
            "carriers_hz": list(validated_carriers),
            "sample_rate_hz": int(resolved_rate),
            "captured_sample_rate_hz": last_captured_rate,
            "channels": 1,
            "captured_channels": last_captured_channels,
            "window_s": win,
            "max_payload_bytes": max_payload,
            "fragmented": seen_fragment_session,
            "frame_version": FRAME_VERSION_FRAGMENT if seen_fragment_session else FRAME_VERSION,
            "msg_id": active_msg_id,
            "frag_total": active_frag_total,
            "fragments_received": active_fragments_received,
            "windows_captured": windows_captured,
            "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }
        if resolved_jsonl:
            RotatingJsonlWriter(
                resolved_jsonl, max_total_bytes=max_jsonl_bytes
            ).append(record)
        return record
    finally:
        acoustic_probe._stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)
        acoustic_probe.release_alsa_lock(alsa_fh)
        alsa_fh = None
        instance_lock.release()
        for path in (cap_wav, (cap_wav + ".ready") if cap_wav else None):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_carriers(raw: Optional[str]) -> Optional[Tuple[float, ...]]:
    if not raw:
        return None
    return tuple(float(x.strip()) for x in raw.split(",") if x.strip())


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Stage 2 half-duplex ultrasonic BFSK/4-FSK packet modem. "
            f"Hardware TX/RX requires {ENV_OPT_IN}=1."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--modulation", choices=(MOD_BFSK, MOD_4FSK), default=MOD_BFSK)
        p.add_argument("--fec", choices=(FEC_HAMMING74, FEC_REP3), default=FEC_HAMMING74)
        p.add_argument("--carriers", default=None, help="Comma-separated carriers in Hz (18500-21500)")
        p.add_argument(
            "--rate",
            type=int,
            default=None,
            help=(
                f"Audio sample rate in Hz (default: auto-load recommended_sample_rate_hz "
                f"from sweep report, or {DEFAULT_SAMPLE_RATE} Hz when unavailable)"
            ),
        )
        p.add_argument("--sweep-report", default=DEFAULT_SWEEP_REPORT_PATH)
        p.add_argument(
            "--card",
            type=int,
            default=acoustic_probe.ALSA_CARD,
            help=f"ALSA card number (default: {acoustic_probe.ALSA_CARD})",
        )
        p.add_argument(
            "--capture-dev",
            type=int,
            default=acoustic_probe.ALSA_CAPTURE_DEV,
            help=f"ALSA capture PCM device number (default: {acoustic_probe.ALSA_CAPTURE_DEV})",
        )
        p.add_argument(
            "--play-dev",
            type=int,
            default=None,
            help="Optional ALSA playback PCM device number for tinyplay -d",
        )
        p.add_argument("--alsa-lock", default=ALSA_LOCK)
        p.add_argument("--lockfile", default=DEFAULT_LOCK_FILE)
        p.add_argument("--jsonl", default=DEFAULT_EVENTS_JSONL_PATH)
        p.add_argument("--max-jsonl-bytes", type=int, default=DEFAULT_STORAGE_CAP_BYTES)

    p_tx = sub.add_parser("tx", help="Transmit a framed ultrasonic packet via tinyplay")
    _add_common(p_tx)
    p_tx.add_argument("--text", default=None, help="UTF-8 payload string")
    p_tx.add_argument("--hex", dest="hex_payload", default=None, help="Hex-encoded payload bytes")
    p_tx.add_argument(
        "--window",
        type=float,
        default=MAX_WINDOW_S,
        help=f"Bounded TX/RX window budget in seconds ({MIN_WINDOW_S:.1f}-{MAX_WINDOW_S:.1f}, default: {MAX_WINDOW_S:.1f})",
    )
    p_tx.add_argument(
        "--no-fragment",
        action="store_true",
        help="Reject payloads exceeding a single window instead of fragmenting into v2 bursts",
    )
    p_tx.add_argument(
        "--msg-id",
        type=int,
        default=None,
        help="Optional explicit 0-255 message ID for fragmented v2 frames",
    )
    p_tx.add_argument("--tinyplay", default=TINYPLAY)

    p_rx = sub.add_parser("rx", help="Capture bounded window(s) via tinycap and demodulate")
    _add_common(p_rx)
    p_rx.add_argument("--window", type=float, default=DEFAULT_WINDOW_S)
    p_rx.add_argument(
        "--max-windows",
        type=int,
        default=None,
        help="Maximum bounded capture windows to collect for multi-fragment reassembly",
    )
    p_rx.add_argument(
        "--session-timeout",
        type=float,
        default=DEFAULT_RX_SESSION_TIMEOUT_S,
        help=f"Multi-window fragment reassembly timeout in seconds (default: {DEFAULT_RX_SESSION_TIMEOUT_S:.1f})",
    )
    p_rx.add_argument("--tinycap", default=TINYCAP)

    p_lb = sub.add_parser("loopback", help="Offline in-memory modulate + demodulate self-check")
    _add_common(p_lb)
    p_lb.add_argument("--text", default="GHOST-DECK-ULTRASONIC-TEST")
    p_lb.add_argument(
        "--window",
        type=float,
        default=MAX_WINDOW_S,
        help=f"Per-burst window budget in seconds for loopback fragmentation (default: {MAX_WINDOW_S:.1f})",
    )

    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    acoustic_probe.install_signal_handlers()
    acoustic_probe.reset_stop_flag()
    args = parse_args(argv)
    carriers = _parse_carriers(args.carriers)

    if args.command == "tx":
        if args.hex_payload is not None:
            payload = bytes.fromhex(args.hex_payload)
        elif args.text is not None:
            payload = args.text.encode("utf-8")
        else:
            payload = b"GHOST"
        res = transmit_packet(
            payload,
            modulation=args.modulation,
            fec=args.fec,
            carriers_hz=carriers,
            sweep_report_path=args.sweep_report,
            sample_rate=args.rate,
            window_s=args.window,
            tinyplay_bin=args.tinyplay,
            alsa_lock=args.alsa_lock,
            lock_file=args.lockfile,
            jsonl_path=args.jsonl,
            max_jsonl_bytes=args.max_jsonl_bytes,
            card=args.card,
            play_dev=args.play_dev,
            allow_fragmentation=not args.no_fragment,
            msg_id=args.msg_id,
        )
    elif args.command == "rx":
        res = receive_packet(
            modulation=args.modulation,
            fec=args.fec,
            carriers_hz=carriers,
            sweep_report_path=args.sweep_report,
            sample_rate=args.rate,
            window_s=args.window,
            tinycap_bin=args.tinycap,
            alsa_lock=args.alsa_lock,
            lock_file=args.lockfile,
            jsonl_path=args.jsonl,
            max_jsonl_bytes=args.max_jsonl_bytes,
            card=args.card,
            capture_dev=args.capture_dev,
            max_windows=args.max_windows,
            session_timeout_s=args.session_timeout,
        )
    else:
        payload = args.text.encode("utf-8")
        loopback_rate = args.rate if args.rate is not None else DEFAULT_SAMPLE_RATE
        bundle = modulate_fragmented_packet(
            payload,
            modulation=args.modulation,
            fec=args.fec,
            carriers_hz=carriers,
            sample_rate=loopback_rate,
            window_s=_bound_window(args.window),
        )
        reassembler = FragmentReassembler()
        last_demod: Dict[str, Any] = {}
        reasm: Dict[str, Any] = {}
        for frag_mod in bundle["fragments"]:
            demod = demodulate_samples(
                frag_mod["samples"],
                modulation=args.modulation,
                fec=args.fec,
                carriers_hz=frag_mod["carriers_hz"],
                sample_rate=frag_mod["sample_rate"],
            )
            reasm = reassembler.add_fragment(demod)
            demod_copy = dict(demod)
            demod_copy.pop("payload", None)
            last_demod = demod_copy
        rx_bytes = reasm.get("payload") if reasm.get("complete") else b""
        if not isinstance(rx_bytes, bytes):
            rx_bytes = b""
        ber = measure_ber(payload, rx_bytes)
        res = {
            "stage": "offline_loopback",
            "status": "OK" if reasm.get("complete") and rx_bytes == payload else "FAIL",
            "fragmented": bundle["fragmented"],
            "frag_total": bundle["frag_total"],
            "max_burst_duration_s": bundle["max_burst_duration_s"],
            "duration_s": bundle["total_duration_s"],
            "ber": ber,
            "demod": last_demod,
        }

    sys.stdout.write(json.dumps(res, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
