"""Parsers for lk2nd banners, Linux 7.3.0 dmesg, and LineageOS 18.1 recovery audits.

Implements offline, Python 3 stdlib-only verification for the first three
real-signal checks defined in ``feasibility_matrix.REAL_SIGNAL_VERIFICATION_PLAN``:
1. ``lk2nd_ram_boot_banner``: ``fastboot getvar`` / USB banner confirmation.
2. ``mainline_linux_dmesg``: ``uname -r`` (Linux 7.3.x) and ``dmesg`` driver
   presence for ``pm8953``, ``goodix``, ``msm`` DRM panel probe, and ``wcn36xx``.
3. ``cold_reboot_lineageos_recovery``: LineageOS 18.1 return with
   ``deck_watchdog.sh``, ``/dev/diag``, and ``:8400`` healthy.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from . import (
    FAIL_STAGE_VERIFICATION,
    STATUS_FAIL,
    STATUS_OK,
)

_GETVAR_LINE_RE = re.compile(
    r"^(?:\(bootloader\)\s+)?(?P<key>[A-Za-z0-9_.:-]+)\s*:\s*(?P<val>.*)$"
)
_LK2ND_VERSION_RE = re.compile(r"lk2nd[^\s,;]*", re.IGNORECASE)
_KERNEL_RELEASE_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?[^\s]*)\b")

# Required mainline Linux 7.3.0 subsystems from feasibility_matrix.py:L145-L149.
MAINLINE_SUBSYSTEM_PATTERNS: Dict[str, Tuple[re.Pattern[str], ...]] = {
    "pm8953": (
        re.compile(r"\bpm8953\b", re.IGNORECASE),
        re.compile(r"\bqcom-spmi-pmic\b", re.IGNORECASE),
        re.compile(r"\bpm8953-regulators\b", re.IGNORECASE),
    ),
    "goodix": (
        re.compile(r"\bgoodix(?:[-_ ]ts|\b)", re.IGNORECASE),
        re.compile(r"\bGoodix-TS\b"),
    ),
    "msm_drm": (
        re.compile(r"\bmsm\b.*\b(?:drm|mdss|dsi)\b", re.IGNORECASE),
        re.compile(r"\b(?:drm|mdss_dsi|dsi_mgr)\b.*\b(?:msm|nt51021b|panel)\b", re.IGNORECASE),
        re.compile(r"\[drm\]\s+Initialized\s+msm\b", re.IGNORECASE),
        re.compile(r"\bnt51021b\b", re.IGNORECASE),
    ),
    "wcn36xx": (
        re.compile(r"\bwcn36xx\b", re.IGNORECASE),
        re.compile(r"\bwcnss\b", re.IGNORECASE),
    ),
}

_PROBE_ERROR_RE = re.compile(
    r"(?:probe\s+(?:of\s+\S+\s+)?failed\s+with\s+error|failed\s+to\s+probe|deferred\s+probe\s+pending|Unable\s+to\s+handle\s+kernel|Kernel\s+panic)",
    re.IGNORECASE,
)


def parse_lk2nd_banner(raw_output: str) -> Dict[str, Any]:
    """Parse ``fastboot getvar all`` / ``getvar`` / serial output for an ``lk2nd`` banner."""
    variables: Dict[str, str] = {}
    matched_lines: List[str] = []
    lk2nd_version: Optional[str] = None

    for raw_line in (raw_output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _GETVAR_LINE_RE.match(line)
        if m:
            key = m.group("key").strip().lower()
            val = m.group("val").strip()
            variables[key] = val
        if "lk2nd" in line.lower():
            matched_lines.append(line)
            if lk2nd_version is None:
                vm = _LK2ND_VERSION_RE.search(line)
                if vm:
                    lk2nd_version = vm.group(0)

    lk2nd_detected = bool(matched_lines) or any(
        "lk2nd" in k or "lk2nd" in v.lower() for k, v in variables.items()
    )
    product = variables.get("product") or variables.get("lk2nd:device")
    version_bootloader = variables.get("version-bootloader") or lk2nd_version

    missing_signals: List[str] = []
    if not lk2nd_detected:
        missing_signals.append("lk2nd_banner")

    verified = lk2nd_detected
    return {
        "status": STATUS_OK if verified else STATUS_FAIL,
        "reason": "OK" if verified else FAIL_STAGE_VERIFICATION,
        "verified": verified,
        "lk2nd_detected": lk2nd_detected,
        "version_bootloader": version_bootloader,
        "product": product,
        "variables": variables,
        "matched_lines": matched_lines,
        "missing_signals": missing_signals,
        "detail": (
            f"Confirmed lk2nd RAM boot banner ({version_bootloader or 'lk2nd'})"
            if verified
            else "No lk2nd banner or getvar signature detected in fastboot output"
        ),
    }


def parse_mainline_dmesg(
    uname_output: str,
    dmesg_output: str,
    *,
    expected_kernel_prefix: str = "7.3",
) -> Dict[str, Any]:
    """Verify Linux 7.3.x ``uname -r`` and required TB-X704V driver probes in ``dmesg``."""
    uname_clean = (uname_output or "").strip()
    release_match = _KERNEL_RELEASE_RE.search(uname_clean)
    kernel_release = release_match.group(1) if release_match else (uname_clean or None)
    kernel_version_matched = bool(
        kernel_release and kernel_release.startswith(expected_kernel_prefix)
    )

    lines = (dmesg_output or "").splitlines()
    subsystems: Dict[str, Dict[str, Any]] = {}
    missing_subsystems: List[str] = []
    errors: List[str] = []

    if not kernel_version_matched:
        errors.append(
            f"Expected kernel release starting with '{expected_kernel_prefix}', got {kernel_release!r}"
        )

    for subsys, patterns in MAINLINE_SUBSYSTEM_PATTERNS.items():
        matched: List[str] = []
        subsys_errors: List[str] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            if any(pat.search(line) for pat in patterns):
                matched.append(line)
                if _PROBE_ERROR_RE.search(line):
                    subsys_errors.append(line)

        present = len(matched) > 0
        healthy = present and len(subsys_errors) == 0
        subsystems[subsys] = {
            "present": present,
            "healthy": healthy,
            "matched_count": len(matched),
            "sample_lines": matched[:5],
            "probe_errors": subsys_errors[:5],
        }
        if not present:
            missing_subsystems.append(subsys)
        elif subsys_errors:
            errors.append(f"Subsystem '{subsys}' reported probe error: {subsys_errors[0]}")

    verified = kernel_version_matched and not missing_subsystems and not errors
    return {
        "status": STATUS_OK if verified else STATUS_FAIL,
        "reason": "OK" if verified else FAIL_STAGE_VERIFICATION,
        "verified": verified,
        "kernel_release": kernel_release,
        "expected_kernel_prefix": expected_kernel_prefix,
        "kernel_version_matched": kernel_version_matched,
        "subsystems": subsystems,
        "missing_subsystems": missing_subsystems,
        "errors": errors,
        "detail": (
            f"Mainline Linux {kernel_release} verified with pm8953, goodix, msm DRM, and wcn36xx"
            if verified
            else (
                "Mainline boot verification incomplete: "
                + "; ".join(
                    ([f"missing={','.join(missing_subsystems)}"] if missing_subsystems else [])
                    + errors
                )
            )
        ),
    }


def _parse_bool_flag(raw: Optional[str]) -> Optional[bool]:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "ok", "up", "healthy", "present"):
        return True
    if val in ("0", "false", "no", "fail", "down", "missing", "absent"):
        return False
    return None


def parse_recovery_audit(raw_output: str) -> Dict[str, Any]:
    """Parse LineageOS 18.1 cold-reboot recovery check output.

    Accepts structured ``KEY=VALUE`` lines produced by the live capture audit shell
    probe (``LINEAGE_VERSION=...``, ``UNAME=...``, ``DECK_WATCHDOG=...``,
    ``DEV_DIAG=...``, ``PORT_8400=...``) as well as plain command output lines.
    """
    kv: Dict[str, str] = {}
    for raw_line in (raw_output or "").splitlines():
        line = raw_line.strip()
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().upper()
            if key and re.fullmatch(r"[A-Z0-9_]+", key):
                kv[key] = v.strip()

    raw_lower = (raw_output or "").lower()

    lineage_version = kv.get("LINEAGE_VERSION", "").strip()
    uname_val = kv.get("UNAME", "").strip()
    lineageos_detected = bool(
        (lineage_version and lineage_version.lower() not in ("", "unknown", "none"))
        or "lineage" in raw_lower
        or "3.18.140" in uname_val
        or "3.18.140" in raw_lower
    )

    watchdog_flag = _parse_bool_flag(kv.get("DECK_WATCHDOG"))
    if watchdog_flag is None:
        watchdog_flag = "deck_watchdog.sh" in raw_lower and "missing" not in raw_lower

    diag_flag = _parse_bool_flag(kv.get("DEV_DIAG"))
    if diag_flag is None:
        diag_flag = "/dev/diag" in raw_lower and "missing" not in raw_lower

    port_8400_flag = _parse_bool_flag(kv.get("PORT_8400"))
    if port_8400_flag is None:
        port_8400_flag = (":8400" in raw_lower or "0x20d0" in raw_lower) and "down" not in raw_lower

    checks = {
        "lineageos_detected": lineageos_detected,
        "deck_watchdog": bool(watchdog_flag),
        "dev_diag": bool(diag_flag),
        "port_8400": bool(port_8400_flag),
    }
    missing_checks = [name for name, ok in checks.items() if not ok]
    verified = len(missing_checks) == 0

    return {
        "status": STATUS_OK if verified else STATUS_FAIL,
        "reason": "OK" if verified else FAIL_STAGE_VERIFICATION,
        "verified": verified,
        "lineage_version": lineage_version or None,
        "kernel_release": uname_val or None,
        "checks": checks,
        "missing_checks": missing_checks,
        "detail": (
            "LineageOS 18.1 cold-reboot recovery verified (deck_watchdog.sh, /dev/diag, :8400 healthy)"
            if verified
            else f"LineageOS recovery audit incomplete; failing checks: {', '.join(missing_checks)}"
        ),
    }
