#!/usr/bin/env python3
"""Pure-Python stdlib ELF .modinfo vermagic and SHA-256 inspector for .ko modules.

Guardrails:
- OFFLINE-FIRST: Python 3 stdlib only; no external `modinfo`/`readelf` dependency.
- ZERO-MOCK: never fabricates vermagic or checksums when files are missing/invalid.
- SELF-HEALING: refuses symlinks via ``os.path.islink`` and ``O_NOFOLLOW``, and
  fails closed on non-ELF inputs, missing ``.modinfo`` sections, or ``vermagic``
  mismatches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import EXPECTED_KERNEL_RELEASE
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import EXPECTED_KERNEL_RELEASE

_ELF_MAGIC = b"\x7fELF"


def read_file_no_symlink(path: Path) -> Tuple[Optional[bytes], Optional[str]]:
    """Read raw bytes of ``path`` while refusing symlinks via ``O_NOFOLLOW``."""
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return None, f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return None, f"MISSING_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read(), None
    except OSError as exc:
        return None, f"READ_ERROR:{exc.errno}:{p_str}"


def parse_elf_modinfo(raw: bytes) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """Parse ELF32/ELF64 ``.modinfo`` section into a ``{key: value}`` dictionary."""
    if len(raw) < 52 or raw[:4] != _ELF_MAGIC:
        return None, "NOT_ELF"

    ei_class = raw[4]
    ei_data = raw[5]
    if ei_data == 1:
        endian = "<"
    elif ei_data == 2:
        endian = ">"
    else:
        return None, f"INVALID_ELF_ENDIAN:{ei_data}"

    if ei_class == 1:
        # ELF32 header: e_shoff (32), e_shentsize (46), e_shnum (48), e_shstrndx (50)
        if len(raw) < 52:
            return None, "TRUNCATED_ELF32_HEADER"
        e_shoff = struct.unpack_from(f"{endian}I", raw, 32)[0]
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(f"{endian}HHH", raw, 46)
        sh_fmt = f"{endian}IIIIIIIIII"
        sh_min_size = 40
    elif ei_class == 2:
        # ELF64 header: e_shoff (40), e_shentsize (58), e_shnum (60), e_shstrndx (62)
        if len(raw) < 64:
            return None, "TRUNCATED_ELF64_HEADER"
        e_shoff = struct.unpack_from(f"{endian}Q", raw, 40)[0]
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(f"{endian}HHH", raw, 58)
        sh_fmt = f"{endian}IIQQQQIIQQ"
        sh_min_size = 64
    else:
        return None, f"INVALID_ELF_CLASS:{ei_class}"

    if e_shoff == 0 or e_shnum == 0 or e_shentsize < sh_min_size:
        return None, "MISSING_SECTION_HEADERS"
    if e_shstrndx >= e_shnum:
        return None, "INVALID_SHSTRNDX"

    sh_table_end = e_shoff + e_shentsize * e_shnum
    if sh_table_end > len(raw):
        return None, "TRUNCATED_SECTION_TABLE"

    def _read_sh(idx: int) -> Tuple[int, int, int]:
        off = e_shoff + idx * e_shentsize
        fields = struct.unpack_from(sh_fmt, raw, off)
        sh_name = fields[0]
        sh_offset = fields[4]
        sh_size = fields[5]
        return sh_name, sh_offset, sh_size

    _, strtab_off, strtab_size = _read_sh(e_shstrndx)
    if strtab_off + strtab_size > len(raw):
        return None, "TRUNCATED_SHSTRTAB"
    strtab = raw[strtab_off : strtab_off + strtab_size]

    def _section_name(name_off: int) -> str:
        if name_off >= len(strtab):
            return ""
        end = strtab.find(b"\x00", name_off)
        if end == -1:
            end = len(strtab)
        return strtab[name_off:end].decode("ascii", errors="replace")

    modinfo_bytes: Optional[bytes] = None
    for idx in range(e_shnum):
        sh_name, sh_offset, sh_size = _read_sh(idx)
        if _section_name(sh_name) == ".modinfo":
            if sh_offset + sh_size > len(raw):
                return None, "TRUNCATED_MODINFO_SECTION"
            modinfo_bytes = raw[sh_offset : sh_offset + sh_size]
            break

    if modinfo_bytes is None:
        return None, "MISSING_MODINFO_SECTION"

    entries: Dict[str, str] = {}
    for token in modinfo_bytes.split(b"\x00"):
        if not token:
            continue
        decoded = token.decode("utf-8", errors="replace")
        if "=" in decoded:
            key, val = decoded.split("=", 1)
            entries[key.strip()] = val.strip()

    return entries, None


def extract_vermagic_release(vermagic: Optional[str]) -> Optional[str]:
    """Return the kernel release prefix (first whitespace token) of a vermagic string."""
    if not vermagic:
        return None
    tokens = vermagic.strip().split()
    return tokens[0] if tokens else None


def inspect_ko_file(
    path: Path,
    *,
    expected_vermagic: str = EXPECTED_KERNEL_RELEASE,
    rel_base: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect a ``.ko`` file for SHA-256 digest and ELF ``.modinfo`` ``vermagic``."""
    p_str = os.fspath(path)
    rel_path = (
        os.path.relpath(p_str, os.fspath(rel_base))
        if rel_base is not None
        else os.path.basename(p_str)
    )
    raw, read_err = read_file_no_symlink(path)
    if read_err is not None or raw is None:
        return {
            "ok": False,
            "path": p_str,
            "rel_path": rel_path,
            "sha256": None,
            "size_bytes": 0,
            "module_name": None,
            "vermagic": None,
            "vermagic_release": None,
            "expected_vermagic": expected_vermagic,
            "vermagic_match": False,
            "error": read_err,
        }

    digest = hashlib.sha256(raw).hexdigest()
    modinfo, elf_err = parse_elf_modinfo(raw)
    if elf_err is not None or modinfo is None:
        return {
            "ok": False,
            "path": p_str,
            "rel_path": rel_path,
            "sha256": digest,
            "size_bytes": len(raw),
            "module_name": None,
            "vermagic": None,
            "vermagic_release": None,
            "expected_vermagic": expected_vermagic,
            "vermagic_match": False,
            "error": elf_err,
        }

    vermagic = modinfo.get("vermagic")
    vermagic_release = extract_vermagic_release(vermagic)
    vermagic_match = bool(
        vermagic_release is not None and vermagic_release == expected_vermagic
    )
    module_name = modinfo.get("name") or path.stem.replace("-", "_")
    error = None
    if vermagic is None:
        error = "MISSING_VERMAGIC"
    elif not vermagic_match:
        error = f"VERMAGIC_MISMATCH:{vermagic_release}!={expected_vermagic}"

    return {
        "ok": vermagic_match,
        "path": p_str,
        "rel_path": rel_path,
        "sha256": digest,
        "size_bytes": len(raw),
        "module_name": module_name,
        "vermagic": vermagic,
        "vermagic_release": vermagic_release,
        "expected_vermagic": expected_vermagic,
        "vermagic_match": vermagic_match,
        "error": error,
    }


def inspect_staged_modules_dir(
    stage_dir: Path,
    *,
    expected_vermagic: str = EXPECTED_KERNEL_RELEASE,
) -> Dict[str, Any]:
    """Discover and verify all staged ``.ko`` files under ``stage_dir``."""
    s_str = os.fspath(stage_dir)
    if os.path.islink(s_str):
        return {
            "ok": False,
            "status": "FAIL",
            "reason": "UNSAFE_SYMLINK",
            "stage_dir": s_str,
            "expected_vermagic": expected_vermagic,
            "ko_count": 0,
            "vermagic_all_match": False,
            "ko_modules": [],
            "errors": [f"UNSAFE_SYMLINK:{s_str}"],
        }
    if not os.path.isdir(s_str):
        return {
            "ok": False,
            "status": "FAIL",
            "reason": "STAGE_DIR_MISSING",
            "stage_dir": s_str,
            "expected_vermagic": expected_vermagic,
            "ko_count": 0,
            "vermagic_all_match": False,
            "ko_modules": [],
            "errors": [f"STAGE_DIR_MISSING:{s_str}"],
        }

    ko_paths: List[Path] = []
    # Do not follow symlinks while walking (real `make modules_install` creates
    # lib/modules/<ver>/build and source symlinks to the kernel tree).
    for root, _dirs, files in os.walk(s_str, followlinks=False):
        for fname in sorted(files):
            if fname.endswith(".ko"):
                ko_paths.append(Path(root) / fname)
    ko_paths.sort(key=lambda p: os.fspath(p))

    if not ko_paths:
        return {
            "ok": False,
            "status": "FAIL",
            "reason": "ZERO_KO_MODULES",
            "stage_dir": s_str,
            "expected_vermagic": expected_vermagic,
            "ko_count": 0,
            "vermagic_all_match": False,
            "ko_modules": [],
            "errors": ["ZERO_KO_MODULES"],
        }

    modules: List[Dict[str, Any]] = []
    errors: List[str] = []
    for ko in ko_paths:
        info = inspect_ko_file(
            ko,
            expected_vermagic=expected_vermagic,
            rel_base=stage_dir,
        )
        modules.append(info)
        if not info["ok"]:
            errors.append(f"{info['rel_path']}:{info['error']}")

    all_match = all(m["vermagic_match"] for m in modules)
    ok = len(errors) == 0 and all_match
    reason = "OK" if ok else "VERMAGIC_MISMATCH"
    if not ok and any("UNSAFE_SYMLINK" in e for e in errors):
        reason = "UNSAFE_SYMLINK"

    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "reason": reason,
        "stage_dir": s_str,
        "expected_vermagic": expected_vermagic,
        "ko_count": len(modules),
        "vermagic_all_match": all_match,
        "ko_modules": modules,
        "errors": errors,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect ELF .modinfo vermagic and SHA-256 of .ko kernel modules."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ko", type=Path, help="Path to a single .ko module file.")
    group.add_argument(
        "--stage-dir",
        type=Path,
        help="Path to a staged modules directory (from make modules_install).",
    )
    parser.add_argument(
        "--expected-vermagic",
        default=EXPECTED_KERNEL_RELEASE,
        help=f"Expected kernel release vermagic (default: {EXPECTED_KERNEL_RELEASE}).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.ko is not None:
        result = inspect_ko_file(args.ko, expected_vermagic=args.expected_vermagic)
    else:
        result = inspect_staged_modules_dir(
            args.stage_dir, expected_vermagic=args.expected_vermagic
        )
    if args.compact:
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
