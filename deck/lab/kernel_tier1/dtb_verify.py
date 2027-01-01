#!/usr/bin/env python3
"""DTB and Image.gz-dtb byte-match verifier for TB-X704V (MSM8953).

Parses Flattened Device Tree (FDT, magic ``0xd00dfeed``) headers and verifies:
- Standalone ``tbx704-msm8953-qrd.dtb`` matches exact ``252,059``-byte FDT
  ``totalsize`` and file length.
- Assembled ``Image.gz-dtb`` begins with a gzip stream (``1f 8b``) and appends
  a valid FDT whose ``totalsize`` equals both ``252,059`` bytes and the exact
  remaining bytes of ``Image.gz-dtb``.
- Optional byte-for-byte match between the DTB embedded in ``Image.gz-dtb`` and
  a standalone ``tbx704-msm8953-qrd.dtb``.
- Optional verification of the live/stock ``boot.img`` FDT at offset
  ``10,929,399`` with ``totalsize == 252,059``.

Guardrails:
- OFFLINE-FIRST: Python 3 stdlib only.
- ZERO-MOCK: emits explicit ``STANDBY`` when artifacts are absent and
  ``--allow-standby`` is passed; never synthesizes DTB sizes or offsets.
- SELF-HEALING: refuses symlinks and fails closed (non-zero exit) on any size,
  magic, header, or byte-match discrepancy.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    from deck.lab.kernel_tier1 import (
        EXPECTED_DTB_NAME,
        EXPECTED_DTB_TOTALSIZE,
        EXPECTED_STOCK_BOOT_FDT_OFFSET,
        FDT_MAGIC,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
    )
    from deck.lab.runtime import read_bounded_regular_file
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        EXPECTED_DTB_NAME,
        EXPECTED_DTB_TOTALSIZE,
        EXPECTED_STOCK_BOOT_FDT_OFFSET,
        FDT_MAGIC,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
    )
    from deck.lab.runtime import read_bounded_regular_file

FDT_HEADER_FMT = ">10I"
FDT_HEADER_SIZE = struct.calcsize(FDT_HEADER_FMT)  # 40 bytes
FDT_MAGIC_BYTES = struct.pack(">I", FDT_MAGIC)
GZIP_MAGIC_BYTES = b"\x1f\x8b"
MAX_STANDALONE_DTB_BYTES = 4 * 1024 * 1024
MAX_IMAGE_OR_BOOT_IMG_BYTES = 64 * 1024 * 1024
MAX_KERNEL_DECOMPRESSED_BYTES = 128 * 1024 * 1024
_GZIP_INPUT_CHUNK_BYTES = 65536
_GZIP_OUTPUT_CHUNK_BYTES = 65536


@dataclasses.dataclass(frozen=True)
class FdtHeader:
    magic: int
    totalsize: int
    off_dt_struct: int
    off_dt_strings: int
    off_mem_rsvmap: int
    version: int
    last_comp_version: int
    boot_cpuid_phys: int
    size_dt_strings: int
    size_dt_struct: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "magic": f"0x{self.magic:08x}",
            "totalsize": self.totalsize,
            "off_dt_struct": self.off_dt_struct,
            "off_dt_strings": self.off_dt_strings,
            "off_mem_rsvmap": self.off_mem_rsvmap,
            "version": self.version,
            "last_comp_version": self.last_comp_version,
            "boot_cpuid_phys": self.boot_cpuid_phys,
            "size_dt_strings": self.size_dt_strings,
            "size_dt_struct": self.size_dt_struct,
        }


def parse_fdt_header(buf: bytes, offset: int = 0) -> Tuple[Optional[FdtHeader], Optional[str]]:
    """Parse and sanity-check a 40-byte big-endian FDT header at ``offset``."""
    if offset < 0 or offset + FDT_HEADER_SIZE > len(buf):
        return None, f"FDT_HEADER_TRUNCATED:offset={offset},len={len(buf)}"

    fields = struct.unpack_from(FDT_HEADER_FMT, buf, offset)
    hdr = FdtHeader(*fields)

    if hdr.magic != FDT_MAGIC:
        return None, f"FDT_BAD_MAGIC:0x{hdr.magic:08x}"
    if hdr.totalsize < FDT_HEADER_SIZE:
        return None, f"FDT_INVALID_TOTALSIZE:{hdr.totalsize}"
    if hdr.version < 16 or hdr.last_comp_version > hdr.version:
        return None, f"FDT_INVALID_VERSION:{hdr.version}/{hdr.last_comp_version}"
    if hdr.off_mem_rsvmap < FDT_HEADER_SIZE or hdr.off_mem_rsvmap >= hdr.totalsize:
        return None, f"FDT_INVALID_MEM_RSVMAP_OFFSET:{hdr.off_mem_rsvmap}"
    if hdr.off_dt_struct < FDT_HEADER_SIZE or hdr.off_dt_struct + hdr.size_dt_struct > hdr.totalsize:
        return None, (
            f"FDT_INVALID_STRUCT_BOUNDS:{hdr.off_dt_struct}+{hdr.size_dt_struct}>{hdr.totalsize}"
        )
    if hdr.off_dt_strings < FDT_HEADER_SIZE or hdr.off_dt_strings + hdr.size_dt_strings > hdr.totalsize:
        return None, (
            f"FDT_INVALID_STRINGS_BOUNDS:{hdr.off_dt_strings}+{hdr.size_dt_strings}>{hdr.totalsize}"
        )

    return hdr, None


def _read_regular_file_bytes(
    path: Path,
    *,
    max_bytes: int = MAX_STANDALONE_DTB_BYTES,
) -> Tuple[Optional[bytes], Optional[str]]:
    return read_bounded_regular_file(path, max_bytes=max_bytes)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_standalone_dtb(
    dtb_path: Path,
    *,
    expected_totalsize: int = EXPECTED_DTB_TOTALSIZE,
) -> Dict[str, Any]:
    """Verify a standalone ``tbx704-msm8953-qrd.dtb`` file."""
    data, err = _read_regular_file_bytes(dtb_path, max_bytes=MAX_STANDALONE_DTB_BYTES)
    if err is not None:
        is_missing = err.startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "standalone_dtb",
            "path": os.fspath(dtb_path),
            "expected_dtb_name": EXPECTED_DTB_NAME,
            "expected_totalsize": expected_totalsize,
            "error": err,
        }

    assert data is not None
    hdr, hdr_err = parse_fdt_header(data, 0)
    if hdr_err is not None or hdr is None:
        return {
            "ok": False,
            "status": STATE_FAIL,
            "mode": "standalone_dtb",
            "path": os.fspath(dtb_path),
            "file_size": len(data),
            "expected_totalsize": expected_totalsize,
            "error": hdr_err,
        }

    errors: List[str] = []
    if hdr.totalsize != expected_totalsize:
        errors.append(
            f"DTB_TOTALSIZE_MISMATCH:actual={hdr.totalsize},expected={expected_totalsize}"
        )
    if len(data) != hdr.totalsize:
        errors.append(
            f"DTB_FILE_SIZE_MISMATCH:file_size={len(data)},totalsize={hdr.totalsize}"
        )

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": STATE_PASS if ok else STATE_FAIL,
        "mode": "standalone_dtb",
        "path": os.fspath(dtb_path),
        "expected_dtb_name": EXPECTED_DTB_NAME,
        "file_size": len(data),
        "expected_totalsize": expected_totalsize,
        "dtb_sha256": _sha256_bytes(data),
        "fdt_header": hdr.to_dict(),
        "errors": errors,
    }


def locate_trailing_fdt(buf: bytes) -> Tuple[Optional[int], Optional[FdtHeader], Optional[str]]:
    """Locate the appended FDT at the tail of an ``Image.gz-dtb`` payload.

    Scans all occurrences of ``0xd00dfeed`` (preferring valid headers whose
    ``offset + totalsize == len(buf)``) so coincidental magic bytes inside the
    gzip-compressed kernel stream do not cause false positives.
    """
    candidates: List[Tuple[int, FdtHeader]] = []
    pos = 0
    while True:
        idx = buf.find(FDT_MAGIC_BYTES, pos)
        if idx < 0:
            break
        hdr, hdr_err = parse_fdt_header(buf, idx)
        if hdr is not None and hdr_err is None:
            if idx + hdr.totalsize == len(buf):
                return idx, hdr, None
            candidates.append((idx, hdr))
        pos = idx + 1

    if candidates:
        last_idx, last_hdr = candidates[-1]
        remaining = len(buf) - last_idx
        return (
            last_idx,
            last_hdr,
            f"FDT_TRAILING_BYTES_MISMATCH:offset={last_idx},totalsize={last_hdr.totalsize},remaining={remaining}",
        )
    return None, None, "FDT_MAGIC_NOT_FOUND"


def validate_gzip_prefix(
    prefix: Union[bytes, bytearray, memoryview],
    *,
    max_decompressed_bytes: int = MAX_KERNEL_DECOMPRESSED_BYTES,
) -> Optional[str]:
    """Validate that ``prefix`` is a complete, uncorrupted gzip stream ending at EOF.

    Streams ``prefix`` through ``zlib.decompressobj(16 + zlib.MAX_WBITS)`` in
    bounded chunks, discarding decompressed output while counting total bytes so
    a crafted gzip bomb aborts immediately upon crossing ``max_decompressed_bytes``.
    Returns ``None`` on success or a structured error string on failure.
    """
    if (
        isinstance(max_decompressed_bytes, bool)
        or not isinstance(max_decompressed_bytes, int)
        or max_decompressed_bytes < 0
    ):
        raise ValueError(
            f"max_decompressed_bytes must be a non-negative integer, got {max_decompressed_bytes!r}"
        )

    view = memoryview(prefix)
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    total = 0
    pos = 0

    try:
        while pos < len(view) and not decomp.eof:
            chunk = view[pos : pos + _GZIP_INPUT_CHUNK_BYTES]
            pos += len(chunk)
            pending: Union[bytes, memoryview] = chunk
            while pending and not decomp.eof:
                remaining = max_decompressed_bytes - total
                limit = min(_GZIP_OUTPUT_CHUNK_BYTES, remaining + 1)
                out = decomp.decompress(pending, limit)
                total += len(out)
                if total > max_decompressed_bytes:
                    return (
                        f"IMAGE_GZ_DECOMPRESSED_SIZE_EXCEEDED:max_bytes={max_decompressed_bytes}"
                    )
                pending = decomp.unconsumed_tail

        if not decomp.eof:
            remaining = max_decompressed_bytes - total
            limit = min(_GZIP_OUTPUT_CHUNK_BYTES, remaining + 1)
            flushed = decomp.flush(limit)
            total += len(flushed)
            if total > max_decompressed_bytes:
                return (
                    f"IMAGE_GZ_DECOMPRESSED_SIZE_EXCEEDED:max_bytes={max_decompressed_bytes}"
                )
    except zlib.error as exc:
        return f"IMAGE_GZ_CORRUPT_GZIP_STREAM:{exc}"

    if not decomp.eof:
        return "IMAGE_GZ_TRUNCATED_GZIP_STREAM"

    unfed_bytes = len(view) - pos
    trailing_bytes = len(decomp.unused_data) + unfed_bytes
    if trailing_bytes > 0:
        return f"IMAGE_GZ_TRAILING_BYTES_BEFORE_FDT:bytes={trailing_bytes}"

    return None


def verify_image_gz_dtb(
    image_path: Path,
    *,
    standalone_dtb_path: Optional[Path] = None,
    expected_totalsize: int = EXPECTED_DTB_TOTALSIZE,
    max_decompressed_bytes: int = MAX_KERNEL_DECOMPRESSED_BYTES,
) -> Dict[str, Any]:
    """Verify ``Image.gz-dtb`` gzip prefix, trailing FDT totalsize, and optional DTB byte match."""
    data, err = _read_regular_file_bytes(image_path, max_bytes=MAX_IMAGE_OR_BOOT_IMG_BYTES)
    if err is not None:
        is_missing = err.startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "image_gz_dtb",
            "path": os.fspath(image_path),
            "expected_totalsize": expected_totalsize,
            "error": err,
        }

    assert data is not None
    errors: List[str] = []
    has_gzip_magic = data[:2] == GZIP_MAGIC_BYTES
    if not has_gzip_magic:
        errors.append("IMAGE_GZ_MISSING_GZIP_MAGIC")

    fdt_offset, hdr, fdt_err = locate_trailing_fdt(data)
    if fdt_err is not None:
        errors.append(fdt_err)

    embedded_dtb_sha256: Optional[str] = None
    remaining_bytes: Optional[int] = None
    byte_match_standalone: Optional[bool] = None

    if fdt_offset is not None and hdr is not None:
        remaining_bytes = len(data) - fdt_offset
        if fdt_offset == 0:
            errors.append("IMAGE_GZ_EMPTY_KERNEL_PREFIX")
        elif has_gzip_magic:
            gzip_err = validate_gzip_prefix(
                memoryview(data)[:fdt_offset],
                max_decompressed_bytes=max_decompressed_bytes,
            )
            if gzip_err is not None:
                errors.append(gzip_err)
        if hdr.totalsize != expected_totalsize:
            errors.append(
                f"DTB_TOTALSIZE_MISMATCH:actual={hdr.totalsize},expected={expected_totalsize}"
            )
        if remaining_bytes != hdr.totalsize:
            errors.append(
                f"DTB_REMAINING_BYTES_MISMATCH:remaining={remaining_bytes},totalsize={hdr.totalsize}"
            )
        if fdt_offset + hdr.totalsize <= len(data):
            embedded_dtb = data[fdt_offset : fdt_offset + hdr.totalsize]
            embedded_dtb_sha256 = _sha256_bytes(embedded_dtb)

            if standalone_dtb_path is not None:
                dtb_bytes, dtb_err = _read_regular_file_bytes(
                    standalone_dtb_path, max_bytes=MAX_STANDALONE_DTB_BYTES
                )
                if dtb_err is not None or dtb_bytes is None:
                    errors.append(f"STANDALONE_DTB_ERROR:{dtb_err}")
                    byte_match_standalone = False
                else:
                    byte_match_standalone = embedded_dtb == dtb_bytes
                    if not byte_match_standalone:
                        errors.append("STANDALONE_DTB_BYTE_MISMATCH")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": STATE_PASS if ok else STATE_FAIL,
        "mode": "image_gz_dtb",
        "path": os.fspath(image_path),
        "file_size": len(data),
        "image_sha256": _sha256_bytes(data),
        "has_gzip_magic": has_gzip_magic,
        "fdt_offset": fdt_offset,
        "remaining_bytes": remaining_bytes,
        "expected_totalsize": expected_totalsize,
        "fdt_header": hdr.to_dict() if hdr is not None else None,
        "embedded_dtb_sha256": embedded_dtb_sha256,
        "standalone_dtb_path": os.fspath(standalone_dtb_path) if standalone_dtb_path else None,
        "byte_match_standalone": byte_match_standalone,
        "errors": errors,
    }


def verify_stock_boot_img_fdt(
    boot_img_path: Path,
    *,
    expected_offset: int = EXPECTED_STOCK_BOOT_FDT_OFFSET,
    expected_totalsize: int = EXPECTED_DTB_TOTALSIZE,
) -> Dict[str, Any]:
    """Verify the FDT embedded at ``expected_offset`` in a stock TB-X704V ``boot.img``."""
    data, err = _read_regular_file_bytes(boot_img_path, max_bytes=MAX_IMAGE_OR_BOOT_IMG_BYTES)
    if err is not None:
        is_missing = err.startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "stock_boot_img",
            "path": os.fspath(boot_img_path),
            "expected_offset": expected_offset,
            "expected_totalsize": expected_totalsize,
            "error": err,
        }

    assert data is not None
    hdr, hdr_err = parse_fdt_header(data, expected_offset)
    errors: List[str] = []
    if hdr_err is not None or hdr is None:
        errors.append(hdr_err or "FDT_PARSE_FAILED")
    else:
        if hdr.totalsize != expected_totalsize:
            errors.append(
                f"DTB_TOTALSIZE_MISMATCH:actual={hdr.totalsize},expected={expected_totalsize}"
            )
        if expected_offset + hdr.totalsize > len(data):
            errors.append(
                f"BOOT_IMG_TRUNCATED:offset+totalsize={expected_offset + hdr.totalsize},len={len(data)}"
            )

    ok = len(errors) == 0
    dtb_sha256 = None
    if ok and hdr is not None:
        dtb_sha256 = _sha256_bytes(data[expected_offset : expected_offset + hdr.totalsize])

    return {
        "ok": ok,
        "status": STATE_PASS if ok else STATE_FAIL,
        "mode": "stock_boot_img",
        "path": os.fspath(boot_img_path),
        "file_size": len(data),
        "boot_img_sha256": _sha256_bytes(data),
        "expected_offset": expected_offset,
        "expected_totalsize": expected_totalsize,
        "fdt_header": hdr.to_dict() if hdr is not None else None,
        "embedded_dtb_sha256": dtb_sha256,
        "errors": errors,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify TB-X704V tbx704-msm8953-qrd.dtb (252,059 bytes) standalone, "
            "inside Image.gz-dtb, or at offset 10,929,399 in stock boot.img."
        )
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--image",
        type=Path,
        help="Path to assembled Image.gz-dtb to verify.",
    )
    group.add_argument(
        "--dtb-only",
        type=Path,
        help="Path to standalone tbx704-msm8953-qrd.dtb to verify.",
    )
    group.add_argument(
        "--boot-img",
        type=Path,
        help="Path to stock boot.img to verify FDT at expected offset.",
    )
    parser.add_argument(
        "--dtb",
        type=Path,
        default=None,
        help="Optional standalone DTB for byte-for-byte comparison with --image.",
    )
    parser.add_argument(
        "--expected-totalsize",
        type=int,
        default=EXPECTED_DTB_TOTALSIZE,
        help=f"Expected FDT totalsize in bytes (default: {EXPECTED_DTB_TOTALSIZE}).",
    )
    parser.add_argument(
        "--expected-boot-offset",
        type=int,
        default=EXPECTED_STOCK_BOOT_FDT_OFFSET,
        help=(
            "Expected FDT byte offset in stock boot.img "
            f"(default: {EXPECTED_STOCK_BOOT_FDT_OFFSET})."
        ),
    )
    parser.add_argument(
        "--allow-standby",
        action="store_true",
        help="Exit 0 with STANDBY JSON when target artifact is missing (ZERO-MOCK probe mode).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.image is not None:
        result = verify_image_gz_dtb(
            args.image,
            standalone_dtb_path=args.dtb,
            expected_totalsize=args.expected_totalsize,
        )
    elif args.dtb_only is not None:
        result = verify_standalone_dtb(
            args.dtb_only,
            expected_totalsize=args.expected_totalsize,
        )
    else:
        result = verify_stock_boot_img_fdt(
            args.boot_img,
            expected_offset=args.expected_boot_offset,
            expected_totalsize=args.expected_totalsize,
        )

    if args.compact:
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))

    if result["ok"]:
        return 0
    if args.allow_standby and result.get("status") == STATE_STANDBY:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
