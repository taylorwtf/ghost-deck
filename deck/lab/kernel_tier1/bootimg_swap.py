#!/usr/bin/env python3
"""Pure-Python Android boot.img v0/v1 kernel repacker for TB-X704V.

Parses the 1632-byte (v0) or 1648-byte (v1) ``ANDROID!`` boot image header,
replaces ONLY the kernel payload with a verified ``Image.gz-dtb``, recomputes
``kernel_size``, page-aligned padding, v1 ``recovery_dtbo_offset`` (if present),
and the AOSP SHA-1 ``id`` digest, and writes the repacked image atomically.

The ramdisk, second stage, v1 recovery DTBO, and any trailing AVB/signature
metadata are copied verbatim byte-for-byte so ``magiskboot`` can remain strictly
read-only for ramdisk cpio inspection and cannot re-compress payloads or split
appended DTBs.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- ZERO-MOCK: emits explicit ``STANDBY`` when input artifacts are absent and
  ``--allow-standby`` is passed; never synthesizes boot headers or payloads.
- SELF-HEALING: refuses symlinks, FIFOs, and directory targets; writes via
  exclusive temp file + ``fsync`` + ``os.replace``; verifies byte-for-byte
  kernel and ramdisk integrity after assembly.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
    )
    from deck.lab.runtime import atomic_write_bytes, read_bounded_regular_file
except ImportError:  # pragma: no cover - direct script execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
    )
    from deck.lab.runtime import atomic_write_bytes, read_bounded_regular_file

BOOT_MAGIC = b"ANDROID!"
BOOT_MAGIC_SIZE = 8
BOOT_NAME_SIZE = 16
BOOT_ARGS_SIZE = 512
BOOT_ID_SIZE = 32
BOOT_EXTRA_ARGS_SIZE = 1024

# boot_img_hdr_v0 layout (little-endian, 1632 bytes total):
#   8s   magic
#   10I  kernel_size, kernel_addr, ramdisk_size, ramdisk_addr,
#        second_size, second_addr, tags_addr, page_size,
#        header_version, os_version
#   16s  name
#   512s cmdline
#   32s  id (8 x uint32_t; 20-byte SHA-1 + 12 zero bytes)
#   1024s extra_cmdline
BOOT_HEADER_V0_FMT = "<8s10I16s512s32s1024s"
BOOT_HEADER_V0_SIZE = struct.calcsize(BOOT_HEADER_V0_FMT)  # 1632 bytes

# boot_img_hdr_v1 extension (16 bytes immediately after v0, 1648 bytes total):
#   I recovery_dtbo_size
#   Q recovery_dtbo_offset
#   I header_size
BOOT_HEADER_V1_EXT_FMT = "<IQI"
BOOT_HEADER_V1_EXT_SIZE = struct.calcsize(BOOT_HEADER_V1_EXT_FMT)  # 16 bytes
BOOT_HEADER_V1_SIZE = BOOT_HEADER_V0_SIZE + BOOT_HEADER_V1_EXT_SIZE  # 1648 bytes

OFFSET_KERNEL_SIZE = 8
OFFSET_ID = 576
OFFSET_V1_RECOVERY_DTBO_OFFSET = BOOT_HEADER_V0_SIZE + 4  # 1636

MIN_PAGE_SIZE = 2048
MAX_PAGE_SIZE = 16 * 1024 * 1024
MAX_BOOT_IMG_BYTES = 64 * 1024 * 1024
MAX_KERNEL_IMG_BYTES = 64 * 1024 * 1024
MAX_UINT32 = 0xFFFFFFFF


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def page_align(size: int, page_size: int) -> int:
    """Round ``size`` up to a multiple of ``page_size`` (0 maps to 0)."""
    if size < 0 or page_size <= 0:
        raise ValueError(f"invalid alignment parameters: size={size}, page_size={page_size}")
    if size == 0:
        return 0
    return ((size + page_size - 1) // page_size) * page_size


def _pad_to_page(payload: bytes, page_size: int) -> bytes:
    aligned = page_align(len(payload), page_size)
    pad_len = aligned - len(payload)
    if pad_len == 0:
        return payload
    return payload + (b"\x00" * pad_len)


def compute_boot_id(
    kernel: bytes,
    ramdisk: bytes,
    second: bytes,
    *,
    header_version: int = 0,
    recovery_dtbo: bytes = b"",
) -> bytes:
    """Compute the 32-byte AOSP ``boot_img_hdr.id`` SHA-1 digest."""
    sha = hashlib.sha1()
    for section in (kernel, ramdisk, second):
        sha.update(section)
        sha.update(struct.pack("<I", len(section)))
    if header_version == 1:
        sha.update(recovery_dtbo)
        sha.update(struct.pack("<I", len(recovery_dtbo)))
    elif header_version != 0:
        raise ValueError(f"unsupported header_version for boot id: {header_version}")
    return sha.digest() + (b"\x00" * (BOOT_ID_SIZE - 20))


@dataclasses.dataclass(frozen=True)
class BootImageHeader:
    magic: bytes
    kernel_size: int
    kernel_addr: int
    ramdisk_size: int
    ramdisk_addr: int
    second_size: int
    second_addr: int
    tags_addr: int
    page_size: int
    header_version: int
    os_version: int
    name: bytes
    cmdline: bytes
    id_bytes: bytes
    extra_cmdline: bytes
    recovery_dtbo_size: int = 0
    recovery_dtbo_offset: int = 0
    header_size: int = BOOT_HEADER_V0_SIZE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "magic": self.magic.decode("ascii", errors="replace"),
            "header_version": self.header_version,
            "header_size": self.header_size,
            "page_size": self.page_size,
            "kernel_size": self.kernel_size,
            "kernel_addr": f"0x{self.kernel_addr:08x}",
            "ramdisk_size": self.ramdisk_size,
            "ramdisk_addr": f"0x{self.ramdisk_addr:08x}",
            "second_size": self.second_size,
            "second_addr": f"0x{self.second_addr:08x}",
            "tags_addr": f"0x{self.tags_addr:08x}",
            "os_version": f"0x{self.os_version:08x}",
            "name": self.name.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
            "cmdline": (
                self.cmdline.split(b"\x00", 1)[0]
                + self.extra_cmdline.split(b"\x00", 1)[0]
            ).decode("utf-8", errors="replace"),
            "id_sha1": self.id_bytes[:20].hex(),
            "recovery_dtbo_size": self.recovery_dtbo_size,
            "recovery_dtbo_offset": self.recovery_dtbo_offset,
        }


@dataclasses.dataclass(frozen=True)
class ParsedBootImage:
    header: BootImageHeader
    header_page: bytes
    kernel: bytes
    ramdisk: bytes
    second: bytes
    recovery_dtbo: bytes
    tail: bytes
    kernel_offset: int
    ramdisk_offset: int
    second_offset: int
    recovery_dtbo_offset: int
    tail_offset: int


def parse_boot_image(data: bytes) -> Tuple[Optional[ParsedBootImage], Optional[str]]:
    """Parse and validate an Android v0 or v1 ``boot.img`` binary buffer."""
    if len(data) < BOOT_HEADER_V0_SIZE:
        return None, f"BOOT_HEADER_TRUNCATED:len={len(data)}<{BOOT_HEADER_V0_SIZE}"

    (
        magic,
        kernel_size,
        kernel_addr,
        ramdisk_size,
        ramdisk_addr,
        second_size,
        second_addr,
        tags_addr,
        page_size,
        header_version,
        os_version,
        name,
        cmdline,
        id_bytes,
        extra_cmdline,
    ) = struct.unpack_from(BOOT_HEADER_V0_FMT, data, 0)

    if magic != BOOT_MAGIC:
        return None, f"BOOT_BAD_MAGIC:{magic!r}"

    if header_version not in (0, 1):
        return None, f"UNSUPPORTED_HEADER_VERSION:{header_version}"

    if page_size < MIN_PAGE_SIZE or page_size > MAX_PAGE_SIZE or not _is_power_of_two(page_size):
        return None, f"BOOT_INVALID_PAGE_SIZE:{page_size}"

    if len(data) < page_size:
        return None, f"BOOT_HEADER_PAGE_TRUNCATED:len={len(data)}<page_size={page_size}"

    recovery_dtbo_size = 0
    recovery_dtbo_offset_hdr = 0
    header_size = BOOT_HEADER_V0_SIZE

    if header_version == 1:
        if len(data) < BOOT_HEADER_V1_SIZE:
            return None, f"BOOT_V1_HEADER_TRUNCATED:len={len(data)}<{BOOT_HEADER_V1_SIZE}"
        recovery_dtbo_size, recovery_dtbo_offset_hdr, header_size = struct.unpack_from(
            BOOT_HEADER_V1_EXT_FMT, data, BOOT_HEADER_V0_SIZE
        )
        if header_size < BOOT_HEADER_V1_SIZE or header_size > page_size:
            return None, (
                f"BOOT_INVALID_V1_HEADER_SIZE:header_size={header_size},page_size={page_size}"
            )

    kernel_offset = page_size
    kernel_aligned = page_align(kernel_size, page_size)
    ramdisk_offset = kernel_offset + kernel_aligned
    ramdisk_aligned = page_align(ramdisk_size, page_size)
    second_offset = ramdisk_offset + ramdisk_aligned
    second_aligned = page_align(second_size, page_size)
    recovery_dtbo_offset = second_offset + second_aligned
    recovery_dtbo_aligned = (
        page_align(recovery_dtbo_size, page_size) if header_version == 1 else 0
    )
    tail_offset = recovery_dtbo_offset + recovery_dtbo_aligned

    if tail_offset > len(data):
        return None, (
            f"BOOT_IMAGE_TRUNCATED:required={tail_offset},actual={len(data)},"
            f"page_size={page_size},kernel_size={kernel_size},"
            f"ramdisk_size={ramdisk_size},second_size={second_size},"
            f"recovery_dtbo_size={recovery_dtbo_size}"
        )

    if (
        header_version == 1
        and recovery_dtbo_size > 0
        and recovery_dtbo_offset_hdr != 0
        and recovery_dtbo_offset_hdr != recovery_dtbo_offset
    ):
        return None, (
            f"BOOT_V1_DTBO_OFFSET_MISMATCH:header={recovery_dtbo_offset_hdr},"
            f"expected={recovery_dtbo_offset}"
        )

    header = BootImageHeader(
        magic=magic,
        kernel_size=kernel_size,
        kernel_addr=kernel_addr,
        ramdisk_size=ramdisk_size,
        ramdisk_addr=ramdisk_addr,
        second_size=second_size,
        second_addr=second_addr,
        tags_addr=tags_addr,
        page_size=page_size,
        header_version=header_version,
        os_version=os_version,
        name=name,
        cmdline=cmdline,
        id_bytes=id_bytes,
        extra_cmdline=extra_cmdline,
        recovery_dtbo_size=recovery_dtbo_size,
        recovery_dtbo_offset=recovery_dtbo_offset_hdr,
        header_size=header_size,
    )

    parsed = ParsedBootImage(
        header=header,
        header_page=data[:page_size],
        kernel=data[kernel_offset : kernel_offset + kernel_size],
        ramdisk=data[ramdisk_offset : ramdisk_offset + ramdisk_size],
        second=data[second_offset : second_offset + second_size],
        recovery_dtbo=(
            data[recovery_dtbo_offset : recovery_dtbo_offset + recovery_dtbo_size]
            if header_version == 1 and recovery_dtbo_size > 0
            else b""
        ),
        tail=data[tail_offset:],
        kernel_offset=kernel_offset,
        ramdisk_offset=ramdisk_offset,
        second_offset=second_offset,
        recovery_dtbo_offset=recovery_dtbo_offset,
        tail_offset=tail_offset,
    )
    return parsed, None


def _compare_preserved_headers(
    orig: BootImageHeader,
    swapped: BootImageHeader,
) -> List[str]:
    errors: List[str] = []
    preserved_fields = (
        "magic",
        "kernel_addr",
        "ramdisk_size",
        "ramdisk_addr",
        "second_size",
        "second_addr",
        "tags_addr",
        "page_size",
        "header_version",
        "os_version",
        "name",
        "cmdline",
        "extra_cmdline",
        "recovery_dtbo_size",
        "header_size",
    )
    for field_name in preserved_fields:
        if getattr(orig, field_name) != getattr(swapped, field_name):
            errors.append(f"HEADER_FIELD_MUTATED:{field_name}")
    return errors


def verify_repacked_buffers(
    orig: ParsedBootImage,
    new_kernel_bytes: bytes,
    repacked_bytes: bytes,
) -> Tuple[Optional[ParsedBootImage], List[str]]:
    """Verify ``repacked_bytes`` preserves ramdisk/second/dtbo/tail and embeds ``new_kernel_bytes``."""
    swapped, err = parse_boot_image(repacked_bytes)
    if err is not None or swapped is None:
        return None, [f"REPACKED_PARSE_FAILED:{err}"]

    errors = _compare_preserved_headers(orig.header, swapped.header)

    if swapped.header.kernel_size != len(new_kernel_bytes):
        errors.append(
            f"KERNEL_SIZE_MISMATCH:actual={swapped.header.kernel_size},expected={len(new_kernel_bytes)}"
        )
    if swapped.kernel != new_kernel_bytes:
        errors.append("KERNEL_PAYLOAD_MISMATCH")
    if swapped.ramdisk != orig.ramdisk:
        errors.append("RAMDISK_PAYLOAD_MISMATCH")
    if swapped.second != orig.second:
        errors.append("SECOND_PAYLOAD_MISMATCH")
    if swapped.recovery_dtbo != orig.recovery_dtbo:
        errors.append("RECOVERY_DTBO_PAYLOAD_MISMATCH")
    if swapped.tail != orig.tail:
        errors.append("TAIL_METADATA_MISMATCH")

    expected_id = compute_boot_id(
        new_kernel_bytes,
        orig.ramdisk,
        orig.second,
        header_version=orig.header.header_version,
        recovery_dtbo=orig.recovery_dtbo,
    )
    if swapped.header.id_bytes != expected_id:
        errors.append(
            f"BOOT_ID_MISMATCH:actual={swapped.header.id_bytes[:20].hex()},"
            f"expected={expected_id[:20].hex()}"
        )

    if orig.header.header_version == 1 and orig.header.recovery_dtbo_size > 0:
        if swapped.header.recovery_dtbo_offset != swapped.recovery_dtbo_offset:
            errors.append(
                f"RECOVERY_DTBO_OFFSET_MISMATCH:header={swapped.header.recovery_dtbo_offset},"
                f"actual={swapped.recovery_dtbo_offset}"
            )

    return swapped, errors


def repack_boot_image(
    boot_bytes: bytes,
    new_kernel_bytes: bytes,
) -> Tuple[Optional[bytes], Dict[str, Any]]:
    """Replace only the kernel payload inside a v0/v1 Android ``boot.img`` buffer."""
    orig, parse_err = parse_boot_image(boot_bytes)
    if parse_err is not None or orig is None:
        return None, {
            "ok": False,
            "status": STATE_FAIL,
            "error": parse_err or "BOOT_PARSE_FAILED",
            "errors": [parse_err or "BOOT_PARSE_FAILED"],
        }

    if not new_kernel_bytes:
        return None, {
            "ok": False,
            "status": STATE_FAIL,
            "error": "KERNEL_EMPTY",
            "errors": ["KERNEL_EMPTY"],
        }
    if len(new_kernel_bytes) > MAX_UINT32:
        return None, {
            "ok": False,
            "status": STATE_FAIL,
            "error": f"KERNEL_TOO_LARGE:{len(new_kernel_bytes)}",
            "errors": [f"KERNEL_TOO_LARGE:{len(new_kernel_bytes)}"],
        }

    hdr = orig.header
    page_size = hdr.page_size
    new_id = compute_boot_id(
        new_kernel_bytes,
        orig.ramdisk,
        orig.second,
        header_version=hdr.header_version,
        recovery_dtbo=orig.recovery_dtbo,
    )

    new_header_page = bytearray(orig.header_page)
    struct.pack_into("<I", new_header_page, OFFSET_KERNEL_SIZE, len(new_kernel_bytes))
    new_header_page[OFFSET_ID : OFFSET_ID + BOOT_ID_SIZE] = new_id

    new_kernel_padded = _pad_to_page(new_kernel_bytes, page_size)
    ramdisk_padded = _pad_to_page(orig.ramdisk, page_size)
    second_padded = _pad_to_page(orig.second, page_size)
    recovery_dtbo_padded = (
        _pad_to_page(orig.recovery_dtbo, page_size) if hdr.header_version == 1 else b""
    )

    if hdr.header_version == 1 and hdr.recovery_dtbo_size > 0:
        new_dtbo_offset = (
            page_size + len(new_kernel_padded) + len(ramdisk_padded) + len(second_padded)
        )
        struct.pack_into(
            "<Q", new_header_page, OFFSET_V1_RECOVERY_DTBO_OFFSET, new_dtbo_offset
        )

    repacked = b"".join(
        (
            bytes(new_header_page),
            new_kernel_padded,
            ramdisk_padded,
            second_padded,
            recovery_dtbo_padded,
            orig.tail,
        )
    )

    swapped, verify_errors = verify_repacked_buffers(orig, new_kernel_bytes, repacked)
    if verify_errors or swapped is None:
        return None, {
            "ok": False,
            "status": STATE_FAIL,
            "error": verify_errors[0] if verify_errors else "REPACK_VERIFY_FAILED",
            "errors": verify_errors or ["REPACK_VERIFY_FAILED"],
        }

    return repacked, {
        "ok": True,
        "status": STATE_PASS,
        "header_version": swapped.header.header_version,
        "page_size": swapped.header.page_size,
        "orig_boot_bytes": len(boot_bytes),
        "repacked_boot_bytes": len(repacked),
        "orig_kernel_size": orig.header.kernel_size,
        "new_kernel_size": swapped.header.kernel_size,
        "ramdisk_size": swapped.header.ramdisk_size,
        "second_size": swapped.header.second_size,
        "recovery_dtbo_size": swapped.header.recovery_dtbo_size,
        "tail_size": len(swapped.tail),
        "orig_kernel_sha256": _sha256_bytes(orig.kernel),
        "kernel_sha256": _sha256_bytes(swapped.kernel),
        "ramdisk_sha256": _sha256_bytes(swapped.ramdisk),
        "second_sha256": _sha256_bytes(swapped.second) if swapped.second else None,
        "recovery_dtbo_sha256": (
            _sha256_bytes(swapped.recovery_dtbo) if swapped.recovery_dtbo else None
        ),
        "tail_sha256": _sha256_bytes(swapped.tail) if swapped.tail else None,
        "boot_id_sha1": swapped.header.id_bytes[:20].hex(),
        "repacked_sha256": _sha256_bytes(repacked),
        "header": swapped.header.to_dict(),
        "errors": [],
    }


def inspect_boot_image(boot_path: Path) -> Dict[str, Any]:
    """Parse an Android v0/v1 boot image file and report header and segment metadata."""
    data, err = read_bounded_regular_file(boot_path, max_bytes=MAX_BOOT_IMG_BYTES)
    if err is not None or data is None:
        is_missing = (err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "inspect",
            "boot_img": os.fspath(boot_path),
            "error": err,
        }

    parsed, parse_err = parse_boot_image(data)
    if parse_err is not None or parsed is None:
        return {
            "ok": False,
            "status": STATE_FAIL,
            "mode": "inspect",
            "boot_img": os.fspath(boot_path),
            "file_size": len(data),
            "error": parse_err,
        }

    return {
        "ok": True,
        "status": STATE_PASS,
        "mode": "inspect",
        "boot_img": os.fspath(boot_path),
        "file_size": len(data),
        "boot_sha256": _sha256_bytes(data),
        "header": parsed.header.to_dict(),
        "kernel_offset": parsed.kernel_offset,
        "ramdisk_offset": parsed.ramdisk_offset,
        "second_offset": parsed.second_offset,
        "recovery_dtbo_offset": parsed.recovery_dtbo_offset,
        "tail_offset": parsed.tail_offset,
        "tail_size": len(parsed.tail),
        "kernel_sha256": _sha256_bytes(parsed.kernel),
        "ramdisk_sha256": _sha256_bytes(parsed.ramdisk),
        "second_sha256": _sha256_bytes(parsed.second) if parsed.second else None,
        "recovery_dtbo_sha256": (
            _sha256_bytes(parsed.recovery_dtbo) if parsed.recovery_dtbo else None
        ),
        "tail_sha256": _sha256_bytes(parsed.tail) if parsed.tail else None,
        "errors": [],
    }


def verify_swapped_boot_image(
    orig_boot_path: Path,
    kernel_path: Path,
    swapped_boot_path: Path,
) -> Dict[str, Any]:
    """Independently verify ``swapped_boot_path`` against ``orig_boot_path`` and ``kernel_path``."""
    orig_bytes, orig_err = read_bounded_regular_file(
        orig_boot_path, max_bytes=MAX_BOOT_IMG_BYTES
    )
    if orig_err is not None or orig_bytes is None:
        is_missing = (orig_err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "verify",
            "boot_img": os.fspath(orig_boot_path),
            "kernel_img": os.fspath(kernel_path),
            "swapped_boot_img": os.fspath(swapped_boot_path),
            "error": f"BOOT_READ_FAILED:{orig_err}",
        }

    kernel_bytes, kernel_err = read_bounded_regular_file(
        kernel_path, max_bytes=MAX_KERNEL_IMG_BYTES
    )
    if kernel_err is not None or kernel_bytes is None:
        is_missing = (kernel_err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "verify",
            "boot_img": os.fspath(orig_boot_path),
            "kernel_img": os.fspath(kernel_path),
            "swapped_boot_img": os.fspath(swapped_boot_path),
            "error": f"KERNEL_READ_FAILED:{kernel_err}",
        }

    swapped_bytes, swapped_err = read_bounded_regular_file(
        swapped_boot_path, max_bytes=MAX_BOOT_IMG_BYTES
    )
    if swapped_err is not None or swapped_bytes is None:
        is_missing = (swapped_err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "verify",
            "boot_img": os.fspath(orig_boot_path),
            "kernel_img": os.fspath(kernel_path),
            "swapped_boot_img": os.fspath(swapped_boot_path),
            "error": f"SWAPPED_READ_FAILED:{swapped_err}",
        }

    orig, parse_err = parse_boot_image(orig_bytes)
    if parse_err is not None or orig is None:
        return {
            "ok": False,
            "status": STATE_FAIL,
            "mode": "verify",
            "boot_img": os.fspath(orig_boot_path),
            "kernel_img": os.fspath(kernel_path),
            "swapped_boot_img": os.fspath(swapped_boot_path),
            "error": parse_err,
        }

    swapped, errors = verify_repacked_buffers(orig, kernel_bytes, swapped_bytes)
    ok = len(errors) == 0 and swapped is not None
    return {
        "ok": ok,
        "status": STATE_PASS if ok else STATE_FAIL,
        "mode": "verify",
        "boot_img": os.fspath(orig_boot_path),
        "kernel_img": os.fspath(kernel_path),
        "swapped_boot_img": os.fspath(swapped_boot_path),
        "swapped_boot_bytes": len(swapped_bytes),
        "swapped_boot_sha256": _sha256_bytes(swapped_bytes),
        "kernel_sha256": _sha256_bytes(kernel_bytes),
        "swapped_kernel_sha256": _sha256_bytes(swapped.kernel) if swapped else None,
        "ramdisk_sha256": _sha256_bytes(orig.ramdisk),
        "swapped_ramdisk_sha256": _sha256_bytes(swapped.ramdisk) if swapped else None,
        "boot_id_sha1": swapped.header.id_bytes[:20].hex() if swapped else None,
        "tail_size": len(swapped.tail) if swapped else None,
        "errors": errors,
        "error": errors[0] if errors else None,
    }


def _validate_out_path(out_path: Path) -> Optional[str]:
    out_str = os.fspath(out_path)
    if os.path.islink(out_str):
        return f"UNSAFE_SYMLINK:{out_str}"
    if os.path.isdir(out_str):
        return f"OUTPUT_IS_DIRECTORY:{out_str}"
    parent = out_path.parent
    if os.path.islink(os.fspath(parent)):
        return f"UNSAFE_SYMLINK_PARENT:{parent}"
    if not parent.is_dir():
        return f"OUTPUT_PARENT_MISSING:{parent}"
    return None


def swap_boot_kernel_file(
    boot_path: Path,
    kernel_path: Path,
    out_path: Optional[Path] = None,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Read ``boot_path`` and ``kernel_path``, repack, atomically write ``out_path``, and verify."""
    if not dry_run:
        if out_path is None:
            return {
                "ok": False,
                "status": STATE_FAIL,
                "mode": "swap",
                "error": "OUTPUT_PATH_REQUIRED",
                "errors": ["OUTPUT_PATH_REQUIRED"],
            }
        out_err = _validate_out_path(out_path)
        if out_err is not None:
            return {
                "ok": False,
                "status": STATE_FAIL,
                "mode": "swap",
                "out_img": os.fspath(out_path),
                "error": out_err,
                "errors": [out_err],
            }

    boot_bytes, boot_err = read_bounded_regular_file(
        boot_path, max_bytes=MAX_BOOT_IMG_BYTES
    )
    if boot_err is not None or boot_bytes is None:
        is_missing = (boot_err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "dry_run" if dry_run else "swap",
            "boot_img": os.fspath(boot_path),
            "kernel_img": os.fspath(kernel_path),
            "error": f"BOOT_READ_FAILED:{boot_err}",
            "errors": [f"BOOT_READ_FAILED:{boot_err}"],
        }

    kernel_bytes, kernel_err = read_bounded_regular_file(
        kernel_path, max_bytes=MAX_KERNEL_IMG_BYTES
    )
    if kernel_err is not None or kernel_bytes is None:
        is_missing = (kernel_err or "").startswith("MISSING_FILE:")
        return {
            "ok": False,
            "status": STATE_STANDBY if is_missing else STATE_FAIL,
            "mode": "dry_run" if dry_run else "swap",
            "boot_img": os.fspath(boot_path),
            "kernel_img": os.fspath(kernel_path),
            "error": f"KERNEL_READ_FAILED:{kernel_err}",
            "errors": [f"KERNEL_READ_FAILED:{kernel_err}"],
        }

    repacked, info = repack_boot_image(boot_bytes, kernel_bytes)
    if not info.get("ok") or repacked is None:
        info["mode"] = "dry_run" if dry_run else "swap"
        info["boot_img"] = os.fspath(boot_path)
        info["kernel_img"] = os.fspath(kernel_path)
        return info

    info["mode"] = "dry_run" if dry_run else "swap"
    info["boot_img"] = os.fspath(boot_path)
    info["kernel_img"] = os.fspath(kernel_path)

    if dry_run:
        return info

    assert out_path is not None
    try:
        atomic_write_bytes(out_path, repacked, mode=0o644, prefix=".tmp_bootimg_")
    except OSError as exc:
        err_msg = f"ATOMIC_WRITE_FAILED:{exc.errno}:{exc.strerror}"
        return {
            "ok": False,
            "status": STATE_FAIL,
            "mode": "swap",
            "boot_img": os.fspath(boot_path),
            "kernel_img": os.fspath(kernel_path),
            "out_img": os.fspath(out_path),
            "error": err_msg,
            "errors": [err_msg],
        }

    verify_res = verify_swapped_boot_image(boot_path, kernel_path, out_path)
    if not verify_res.get("ok"):
        return {
            "ok": False,
            "status": STATE_FAIL,
            "mode": "swap",
            "boot_img": os.fspath(boot_path),
            "kernel_img": os.fspath(kernel_path),
            "out_img": os.fspath(out_path),
            "error": verify_res.get("error") or "POST_WRITE_VERIFY_FAILED",
            "errors": verify_res.get("errors") or ["POST_WRITE_VERIFY_FAILED"],
        }

    info["out_img"] = os.fspath(out_path)
    info["out_sha256"] = verify_res["swapped_boot_sha256"]
    return info


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Pure-Python Android boot.img v0/v1 kernel repacker: replaces only "
            "the kernel payload while preserving ramdisk, second stage, v1 "
            "recovery DTBO, and trailing AVB/signature metadata byte-for-byte."
        )
    )
    parser.add_argument(
        "--boot",
        type=Path,
        required=True,
        help="Path to input stock or Magisk-patched Android boot.img.",
    )
    parser.add_argument(
        "--kernel",
        type=Path,
        default=None,
        help="Path to new Image.gz-dtb kernel payload (required unless --inspect).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output path for atomically written repacked boot.img.",
    )
    parser.add_argument(
        "--verify",
        type=Path,
        default=None,
        help="Verify an existing swapped boot.img against --boot and --kernel.",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Inspect --boot header and segment SHA-256 digests without modifying files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and simulate kernel swap in memory without writing --out.",
    )
    parser.add_argument(
        "--allow-standby",
        action="store_true",
        help="Exit 0 with STANDBY JSON when input artifacts are missing.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.inspect:
        result = inspect_boot_image(args.boot)
    elif args.verify is not None:
        if args.kernel is None:
            result = {
                "ok": False,
                "status": STATE_FAIL,
                "mode": "verify",
                "error": "KERNEL_PATH_REQUIRED",
                "errors": ["KERNEL_PATH_REQUIRED"],
            }
        else:
            result = verify_swapped_boot_image(args.boot, args.kernel, args.verify)
    else:
        if args.kernel is None:
            result = {
                "ok": False,
                "status": STATE_FAIL,
                "mode": "dry_run" if args.dry_run else "swap",
                "error": "KERNEL_PATH_REQUIRED",
                "errors": ["KERNEL_PATH_REQUIRED"],
            }
        else:
            result = swap_boot_kernel_file(
                args.boot,
                args.kernel,
                args.out,
                dry_run=args.dry_run,
            )

    if args.compact:
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))

    if result.get("ok"):
        return 0
    if args.allow_standby and result.get("status") == STATE_STANDBY:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
