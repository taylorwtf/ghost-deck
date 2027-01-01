#!/usr/bin/env python3
"""Kconfig fragment and /proc/config.gz validator for TB-X704V Tier-1 kernel flips.

Validates that:
1. All six Tier-1 zero-risk feature groups (and required sub-flags) are enabled
   with ``=y``.
2. Non-Tier-1 out-of-scope flags (``KPROBES``, bare ``BPF_SYSCALL``, ``IIO``,
   ``schedutil``, and orphaned ``f_hid``) are explicitly rejected if enabled
   (``=y`` or ``=m``).
3. Input paths are regular files (never symlinks).

Guardrails:
- OFFLINE-FIRST: Python 3 stdlib only, zero network calls.
- ZERO-MOCK: never fabricates Kconfig entries when a file is missing.
- SELF-HEALING: fails closed on symlinks, malformed lines, or forbidden flags.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import re
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_FRAGMENT_PATH,
        FORBIDDEN_NON_TIER1_EXACT,
        FORBIDDEN_NON_TIER1_PREFIXES,
        FORBIDDEN_NON_TIER1_SUBSTRINGS,
        REQUIRED_TIER1_FLAGS,
        TIER1_FEATURE_GROUPS,
    )
    from deck.lab.runtime import read_bounded_regular_file
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_FRAGMENT_PATH,
        FORBIDDEN_NON_TIER1_EXACT,
        FORBIDDEN_NON_TIER1_PREFIXES,
        FORBIDDEN_NON_TIER1_SUBSTRINGS,
        REQUIRED_TIER1_FLAGS,
        TIER1_FEATURE_GROUPS,
    )
    from deck.lab.runtime import read_bounded_regular_file

MAX_KCONFIG_RAW_BYTES = 4 * 1024 * 1024
MAX_KCONFIG_DECOMPRESSED_BYTES = 8 * 1024 * 1024

_ASSIGN_RE = re.compile(r"^(CONFIG_[A-Za-z0-9_]+)=(.+)$")
_NOT_SET_RE = re.compile(r"^#\s*(CONFIG_[A-Za-z0-9_]+)\s+is\s+not\s+set\s*$")


def is_forbidden_flag(name: str) -> bool:
    """Return True if ``name`` belongs to the explicitly rejected non-Tier-1 set."""
    if name in FORBIDDEN_NON_TIER1_EXACT:
        return True
    for prefix in FORBIDDEN_NON_TIER1_PREFIXES:
        if name.startswith(prefix):
            return True
    for substr in FORBIDDEN_NON_TIER1_SUBSTRINGS:
        if substr in name:
            return True
    return False


def parse_kconfig_text(text: str) -> Tuple[Dict[str, str], List[str]]:
    """Parse Kconfig lines into ``{CONFIG_FOO: value}`` and a list of malformed lines.

    Standard ``# CONFIG_FOO is not set`` lines are recorded with value ``"n"``.
    Blank lines and ordinary comments are ignored.
    """
    parsed: Dict[str, str] = {}
    malformed: List[str] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        not_set = _NOT_SET_RE.match(line)
        if not_set:
            parsed[not_set.group(1)] = "n"
            continue
        if line.startswith("#"):
            continue
        assign = _ASSIGN_RE.match(line)
        if assign:
            parsed[assign.group(1)] = assign.group(2).strip()
            continue
        malformed.append(f"line {lineno}: {raw_line.strip()}")

    return parsed, malformed


def read_kconfig_file(
    path: Path,
    *,
    max_raw_bytes: int = MAX_KCONFIG_RAW_BYTES,
    max_decompressed_bytes: int = MAX_KCONFIG_DECOMPRESSED_BYTES,
) -> Tuple[str, Optional[str]]:
    """Safely read a plain-text Kconfig fragment or gzipped ``/proc/config.gz``.

    Refuses symlinks and non-regular files via ``read_bounded_regular_file`` and
    enforces bounded raw and decompressed byte ceilings.
    Returns ``(text, error_reason)``.
    """
    if (
        isinstance(max_decompressed_bytes, bool)
        or not isinstance(max_decompressed_bytes, int)
        or max_decompressed_bytes < 0
    ):
        raise ValueError(
            f"max_decompressed_bytes must be a non-negative integer, got {max_decompressed_bytes!r}"
        )

    p_str = os.fspath(path)
    raw, err = read_bounded_regular_file(path, max_bytes=max_raw_bytes)
    if err is not None or raw is None:
        return "", err or f"READ_ERROR:{p_str}"

    if raw[:2] == b"\x1f\x8b":
        try:
            chunks: List[bytes] = []
            total = 0
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
                while True:
                    remaining = max_decompressed_bytes - total
                    chunk = gz.read(min(65536, remaining + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_decompressed_bytes:
                        return (
                            "",
                            f"GZIP_ERROR:decompressed size exceeds {max_decompressed_bytes} bytes:{p_str}",
                        )
                    chunks.append(chunk)
            text = b"".join(chunks).decode("utf-8", errors="replace")
        except (OSError, EOFError, zlib.error) as exc:
            return "", f"GZIP_ERROR:{exc}:{p_str}"
    else:
        text = raw.decode("utf-8", errors="replace")

    return text, None


def validate_kconfig_mapping(
    config: Mapping[str, str],
    *,
    malformed_lines: Optional[List[str]] = None,
    require_modules: bool = False,
) -> Dict[str, Any]:
    """Validate a parsed Kconfig mapping against Tier-1 requirements and exclusions."""
    malformed = list(malformed_lines or [])
    missing_or_disabled: List[str] = []
    required_status: Dict[str, str] = {}
    feature_groups: Dict[str, Dict[str, Any]] = {}

    for group_name, flags in TIER1_FEATURE_GROUPS.items():
        group_flags: Dict[str, str] = {}
        group_ok = True
        for flag in flags:
            val = config.get(flag)
            actual = val if val is not None else "ABSENT"
            group_flags[flag] = actual
            required_status[flag] = actual
            if val != "y":
                group_ok = False
                missing_or_disabled.append(f"{flag}={actual}")
        feature_groups[group_name] = {
            "ok": group_ok,
            "flags": group_flags,
        }

    forbidden_enabled: List[Dict[str, str]] = []
    for name, val in sorted(config.items()):
        if is_forbidden_flag(name) and val not in ("n", ""):
            forbidden_enabled.append({"flag": name, "value": val})

    module_flags = sorted(name for name, val in config.items() if val == "m")
    module_errors: List[str] = []
    if require_modules and len(module_flags) == 0:
        module_errors.append(
            "NO_LOADABLE_MODULES: merged config must enable at least one =m driver"
        )

    ok = (
        len(missing_or_disabled) == 0
        and len(forbidden_enabled) == 0
        and len(malformed) == 0
        and len(module_errors) == 0
    )

    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "required_flags": required_status,
        "feature_groups": feature_groups,
        "missing_or_disabled": missing_or_disabled,
        "forbidden_enabled": forbidden_enabled,
        "malformed_lines": malformed,
        "module_flags": module_flags,
        "module_count": len(module_flags),
        "require_modules": bool(require_modules),
        "module_errors": module_errors,
        "total_parsed_entries": len(config),
    }


def _file_error_result(
    base_path: Path,
    profile_paths: Sequence[Path],
    err: str,
    *,
    require_modules: bool,
) -> Dict[str, Any]:
    return {
        "ok": False,
        "status": "FAIL",
        "path": os.fspath(base_path),
        "profiles": [os.fspath(p) for p in profile_paths],
        "error": err,
        "required_flags": {},
        "feature_groups": {},
        "missing_or_disabled": list(REQUIRED_TIER1_FLAGS),
        "forbidden_enabled": [],
        "malformed_lines": [],
        "module_flags": [],
        "module_count": 0,
        "require_modules": bool(require_modules),
        "module_errors": [],
        "total_parsed_entries": 0,
    }


def validate_kconfig_files(
    base_path: Path,
    profile_paths: Sequence[Path] = (),
    *,
    require_modules: bool = True,
) -> Dict[str, Any]:
    """Read, merge, and validate a base Kconfig fragment with modular profile fragments."""
    profiles = tuple(profile_paths)
    base_text, err = read_kconfig_file(base_path)
    if err is not None:
        return _file_error_result(base_path, profiles, err, require_modules=require_modules)

    merged, malformed = parse_kconfig_text(base_text)

    for prof_path in profiles:
        prof_text, prof_err = read_kconfig_file(prof_path)
        if prof_err is not None:
            return _file_error_result(
                base_path, profiles, prof_err, require_modules=require_modules
            )
        prof_parsed, prof_malformed = parse_kconfig_text(prof_text)
        merged.update(prof_parsed)
        malformed.extend(f"{os.fspath(prof_path)}:{m}" for m in prof_malformed)

    result = validate_kconfig_mapping(
        merged,
        malformed_lines=malformed,
        require_modules=require_modules,
    )
    result["path"] = os.fspath(base_path)
    result["profiles"] = [os.fspath(p) for p in profiles]
    result["error"] = None
    return result


def validate_kconfig_file(
    path: Path,
    *,
    profiles: Optional[Sequence[Path]] = None,
    require_modules: Optional[bool] = None,
) -> Dict[str, Any]:
    """Read and validate a Kconfig fragment, `.config`, or `/proc/config.gz`."""
    prof_list = tuple(profiles or ())
    if require_modules is None:
        req_mod = len(prof_list) > 0
    else:
        req_mod = require_modules
    return validate_kconfig_files(path, prof_list, require_modules=req_mod)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate a TB-X704V Tier-1 Kconfig fragment, .config, or /proc/config.gz "
            "against required Tier-1 flags, optional modular driver profiles, and "
            "forbidden non-Tier-1 exclusions."
        )
    )
    parser.add_argument(
        "--fragment",
        type=Path,
        default=DEFAULT_FRAGMENT_PATH,
        help=f"Path to base Kconfig fragment or config.gz (default: {DEFAULT_FRAGMENT_PATH})",
    )
    parser.add_argument(
        "--profile",
        action="append",
        type=Path,
        default=[],
        help="Optional modular driver profile fragment to merge with --fragment (repeatable).",
    )
    parser.add_argument(
        "--require-modules",
        action="store_true",
        help="Fail if merged Kconfig has zero =m module flags (implied when --profile is used).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    require_modules = bool(args.require_modules or args.profile)
    result = validate_kconfig_file(
        args.fragment,
        profiles=args.profile or None,
        require_modules=require_modules,
    )
    if args.compact:
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
