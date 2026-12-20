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
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_FRAGMENT_PATH,
        FORBIDDEN_NON_TIER1_EXACT,
        FORBIDDEN_NON_TIER1_PREFIXES,
        FORBIDDEN_NON_TIER1_SUBSTRINGS,
        REQUIRED_TIER1_FLAGS,
        REQUIRED_TIER1_MODULE_FLAGS,
        TIER1_FEATURE_GROUPS,
        TIER1_MODULE_GROUPS,
    )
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
        REQUIRED_TIER1_MODULE_FLAGS,
        TIER1_FEATURE_GROUPS,
        TIER1_MODULE_GROUPS,
    )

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


def read_kconfig_file(path: Path) -> Tuple[str, Optional[str]]:
    """Safely read a plain-text Kconfig fragment or gzipped ``/proc/config.gz``.

    Refuses symlinks via ``os.path.islink`` and ``O_NOFOLLOW``.
    Returns ``(text, error_reason)``.
    """
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return "", f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return "", f"MISSING_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return "", f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return "", f"READ_ERROR:{exc.errno}:{p_str}"

    if raw[:2] == b"\x1f\x8b":
        try:
            text = gzip.decompress(raw).decode("utf-8", errors="replace")
        except OSError as exc:
            return "", f"GZIP_ERROR:{exc}:{p_str}"
    else:
        text = raw.decode("utf-8", errors="replace")

    return text, None


def validate_kconfig_mapping(
    config: Mapping[str, str],
    *,
    malformed_lines: Optional[List[str]] = None,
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

    missing_or_disabled_modules: List[str] = []
    required_module_status: Dict[str, str] = {}
    module_groups: Dict[str, Dict[str, Any]] = {}

    for group_name, flags in TIER1_MODULE_GROUPS.items():
        group_flags = {}
        group_ok = True
        for flag in flags:
            val = config.get(flag)
            actual = val if val is not None else "ABSENT"
            group_flags[flag] = actual
            required_module_status[flag] = actual
            if val != "m":
                group_ok = False
                missing_or_disabled_modules.append(f"{flag}={actual}")
        module_groups[group_name] = {
            "ok": group_ok,
            "flags": group_flags,
        }

    forbidden_enabled: List[Dict[str, str]] = []
    for name, val in sorted(config.items()):
        if is_forbidden_flag(name) and val not in ("n", ""):
            forbidden_enabled.append({"flag": name, "value": val})

    ok = (
        len(missing_or_disabled) == 0
        and len(missing_or_disabled_modules) == 0
        and len(forbidden_enabled) == 0
        and len(malformed) == 0
    )

    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "required_flags": required_status,
        "feature_groups": feature_groups,
        "missing_or_disabled": missing_or_disabled,
        "required_module_flags": required_module_status,
        "module_groups": module_groups,
        "missing_or_disabled_modules": missing_or_disabled_modules,
        "forbidden_enabled": forbidden_enabled,
        "malformed_lines": malformed,
        "total_parsed_entries": len(config),
    }


def validate_kconfig_file(path: Path) -> Dict[str, Any]:
    """Read and validate a Kconfig fragment, `.config`, or `/proc/config.gz`."""
    text, err = read_kconfig_file(path)
    if err is not None:
        return {
            "ok": False,
            "status": "FAIL",
            "path": os.fspath(path),
            "error": err,
            "required_flags": {},
            "feature_groups": {},
            "missing_or_disabled": list(REQUIRED_TIER1_FLAGS),
            "required_module_flags": {},
            "module_groups": {},
            "missing_or_disabled_modules": list(REQUIRED_TIER1_MODULE_FLAGS),
            "forbidden_enabled": [],
            "malformed_lines": [],
            "total_parsed_entries": 0,
        }

    parsed, malformed = parse_kconfig_text(text)
    result = validate_kconfig_mapping(parsed, malformed_lines=malformed)
    result["path"] = os.fspath(path)
    result["error"] = None
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate a TB-X704V Tier-1 Kconfig fragment, .config, or /proc/config.gz "
            "against required Tier-1 flags and forbidden non-Tier-1 exclusions."
        )
    )
    parser.add_argument(
        "--fragment",
        type=Path,
        default=DEFAULT_FRAGMENT_PATH,
        help=f"Path to Kconfig fragment or config.gz (default: {DEFAULT_FRAGMENT_PATH})",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    result = validate_kconfig_file(args.fragment)
    if args.compact:
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
