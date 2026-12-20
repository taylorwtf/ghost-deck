"""Offline four-gate graduation verifier for TB-X704V mainline bringup.

Evaluates operator-captured offline evidence files against all four steps in
``REAL_SIGNAL_VERIFICATION_PLAN`` (``feasibility_matrix.py``):

1. ``lk2nd_ram_boot_banner``: verifies ``lk2nd`` version/board banner strings
   and confirms zero destructive ``fastboot flash`` / ``erase`` / ``misc`` writes.
2. ``mainline_linux_dmesg``: verifies ``uname -r`` / kernel banner (6.19+/7.3+)
   and ``dmesg`` probe lines for ``pm8953``, ``goodix``, ``msm`` DRM panel,
   and ``wcn36xx``.
3. ``cold_reboot_lineageos_recovery``: verifies post-reboot LineageOS 18.1
   snapshot health markers for ``deck_watchdog.sh``, ``/dev/diag``, and ``:8400``.
4. ``lte_parity_report``: delegates to ``evaluate_lte_parity`` in
   ``lte_parity_gate.py``.

Guardrails:
- ZERO-MOCK: Missing evidence files produce explicit ``STANDBY`` with
  ``missing_gates`` details rather than synthetic pass/fail results.
- NO SYMLINKS: Refuses symlinked evidence files.
- OFFLINE-FIRST: Python 3 standard library only; zero network or subprocess calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    FAIL_BOOT_VERIFICATION,
    FAIL_FORBIDDEN_FLASH_DETECTED,
    FAIL_UNSAFE_INPUT_PATH,
    STANDBY_GATES_INCOMPLETE,
    STANDBY_MISSING_GATE_EVIDENCE,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)
from .feasibility_matrix import REAL_SIGNAL_VERIFICATION_PLAN
from .lte_parity_gate import evaluate_lte_parity, load_qmi_observation_file

MIN_MAINLINE_KERNEL_VERSION: Tuple[int, int] = (6, 19)

# Patterns indicating forbidden persistent flash/erase/partition-write commands in lk2nd logs.
_FORBIDDEN_FLASH_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("fastboot_flash", re.compile(r"\bfastboot\b[^\n]*\bflash(?:all|:raw)?\b", re.IGNORECASE)),
    ("fastboot_erase", re.compile(r"\bfastboot\b[^\n]*\berase\b", re.IGNORECASE)),
    ("fastboot_format", re.compile(r"\bfastboot\b[^\n]*\bformat\b", re.IGNORECASE)),
    ("fastboot_update", re.compile(r"\bfastboot\b[^\n]*\bupdate\b", re.IGNORECASE)),
    ("fastboot_flashing", re.compile(r"\bfastboot\b[^\n]*\bflashing\b", re.IGNORECASE)),
    ("fastboot_set_active", re.compile(r"\bfastboot\b[^\n]*\bset_active\b", re.IGNORECASE)),
    ("fastboot_oem", re.compile(r"\bfastboot\b[^\n]*\boem\b", re.IGNORECASE)),
    ("fastboot_wipe", re.compile(r"\bfastboot\b[^\n]*(?:\bwipe\b|\s-w(?:\s|$))", re.IGNORECASE)),
    ("writing_partition", re.compile(r"\bwriting\s+'?(?:boot|recovery|modem|misc|aboot|system|vendor|userdata)'?", re.IGNORECASE)),
    ("erasing_partition", re.compile(r"\berasing\s+'?(?:boot|recovery|modem|misc|aboot|system|vendor|userdata)'?", re.IGNORECASE)),
)

_LK2ND_TOKEN_RE = re.compile(r"\blk2nd\b", re.IGNORECASE)
_LK2ND_VERSION_RE = re.compile(
    r"(?:lk2nd[-/\s_]*(?:v)?(\d+\.\d+(?:\.\d+)?(?:-[\w.+]+)?)|version[:=\s]+(?:lk2nd[-/\s_]*)?(\d+\.\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_LK2ND_BOARD_RE = re.compile(
    r"\b(msm8953|tb-?x704v?|lenovo[-_\s]*tb-?x704v?|lenovo[-_\s]*kuntao|qcom,msm8953)\b",
    re.IGNORECASE,
)

# Kernel release extractors for uname -r and dmesg Linux version banners.
_LINUX_VERSION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"Linux\s+version\s+(\d+)\.(\d+)(?:\.(\d+))?([^\s]*)", re.IGNORECASE),
    re.compile(r"uname\s+-r\s*[:=]?\s*(\d+)\.(\d+)(?:\.(\d+))?([^\s]*)", re.IGNORECASE),
    re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)([-\w.+]*)\s*$", re.MULTILINE),
)

# Required dmesg driver/subsystem probe patterns from REAL_SIGNAL_VERIFICATION_PLAN Step 2.
REQUIRED_DMESG_DRIVERS: Dict[str, re.Pattern[str]] = {
    "pm8953": re.compile(r"\bpm8953\b", re.IGNORECASE),
    "goodix": re.compile(r"\bgoodix(?:[-_]ts|\b)", re.IGNORECASE),
    "msm_drm_panel": re.compile(
        r"(?:\bmsm\b[^\n]*(?:\bdrm\b|\bmdss\b|\bdsi\b|\bpanel\b|\bnt51021b\b)|"
        r"\bdrm\b[^\n]*(?:\bmsm\b|\bpanel\b|\bnt51021b\b)|"
        r"\bpanel[-_]novatek[-_]nt51021b\b|\bnt51021b\b)",
        re.IGNORECASE,
    ),
    "wcn36xx": re.compile(r"\bwcn36xx\b", re.IGNORECASE),
}

_PROBE_ERROR_RE = re.compile(
    r"(?:probe\s+of\s+\S+\s+failed|failed\s+with\s+error\s+-\d+|deferred\s+probe\s+pending)",
    re.IGNORECASE,
)

# Recovery JSON health marker aliases for Step 3.
RECOVERY_MARKER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "deck_watchdog.sh": ("deck_watchdog.sh", "deck_watchdog", "watchdog"),
    "/dev/diag": ("/dev/diag", "dev_diag", "diag"),
    ":8400": (":8400", "port_8400", "deck_server_8400", "http_8400", "deck_server"),
}

_TRUTHY_STRINGS = frozenset({"ok", "healthy", "running", "active", "present", "up", "true", "pass", "1", "200"})
_FALSY_STRINGS = frozenset({"fail", "failed", "down", "missing", "stopped", "false", "error", "0", "standby"})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _read_text_evidence(path: Union[str, Path]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Read an offline text evidence file safely, rejecting symlinks."""
    target = Path(path)
    if target.is_symlink():
        return None, {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_INPUT_PATH,
            "path": str(target),
            "detail": f"Refusing symlinked evidence file: {target}",
        }
    if not target.is_file():
        return None, {
            "status": STATUS_STANDBY,
            "reason": STANDBY_MISSING_GATE_EVIDENCE,
            "path": str(target),
            "detail": f"Evidence file not found: {target}",
        }
    raw = target.read_bytes()
    return raw.decode("utf-8", errors="replace"), {
        "path": str(target),
        "sha256": _sha256_bytes(raw),
        "size_bytes": len(raw),
    }


def verify_lk2nd_banner(
    log_text: Optional[str] = None,
    *,
    log_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Step 1 verifier: validate lk2nd RAM-boot banner and confirm zero flash commands."""
    gate_name = "lk2nd_ram_boot_banner"
    provenance: Optional[Dict[str, Any]] = None

    if log_text is None:
        if log_path is None or not str(log_path).strip():
            return {
                "gate": gate_name,
                "step": "1",
                "status": STATUS_STANDBY,
                "reason": STANDBY_MISSING_GATE_EVIDENCE,
                "passed": False,
                "detail": "No lk2nd banner log provided; pass --lk2nd-log <path>.",
            }
        loaded_text, meta = _read_text_evidence(log_path)
        if loaded_text is None:
            assert meta is not None
            return {
                "gate": gate_name,
                "step": "1",
                "passed": False,
                **meta,
            }
        log_text = loaded_text
        provenance = meta

    # 1. Confirm zero forbidden flash/erase/partition write commands
    flash_violations: List[Dict[str, Any]] = []
    for line_no, line in enumerate(log_text.splitlines(), start=1):
        for rule_name, pattern in _FORBIDDEN_FLASH_PATTERNS:
            if pattern.search(line):
                flash_violations.append(
                    {"rule": rule_name, "line": line_no, "text": line.strip()[:200]}
                )

    if flash_violations:
        return {
            "gate": gate_name,
            "step": "1",
            "status": STATUS_FAIL,
            "reason": FAIL_FORBIDDEN_FLASH_DETECTED,
            "passed": False,
            "zero_flash_commands": False,
            "flash_violations": flash_violations,
            "provenance": provenance,
            "detail": (
                f"Detected {len(flash_violations)} forbidden flash/erase command(s) in lk2nd log."
            ),
        }

    # 2. Check for lk2nd banner, version, and board/SoC tokens
    has_lk2nd = bool(_LK2ND_TOKEN_RE.search(log_text))
    ver_match = _LK2ND_VERSION_RE.search(log_text)
    detected_version: Optional[str] = None
    if ver_match:
        detected_version = ver_match.group(1) or ver_match.group(2)

    board_matches = sorted({m.group(1) for m in _LK2ND_BOARD_RE.finditer(log_text)})

    missing_signals: List[str] = []
    if not has_lk2nd:
        missing_signals.append("lk2nd_banner_token")
    if not detected_version:
        missing_signals.append("lk2nd_version")
    if not board_matches:
        missing_signals.append("board_or_soc_identifier")

    if missing_signals:
        return {
            "gate": gate_name,
            "step": "1",
            "status": STATUS_FAIL,
            "reason": FAIL_BOOT_VERIFICATION,
            "passed": False,
            "zero_flash_commands": True,
            "lk2nd_detected": has_lk2nd,
            "version": detected_version,
            "board_tokens": board_matches,
            "missing_signals": missing_signals,
            "provenance": provenance,
            "detail": (
                f"lk2nd RAM-boot banner incomplete; missing: {', '.join(missing_signals)}."
            ),
        }

    return {
        "gate": gate_name,
        "step": "1",
        "status": STATUS_OK,
        "reason": "OK",
        "passed": True,
        "zero_flash_commands": True,
        "lk2nd_detected": True,
        "version": detected_version,
        "board_tokens": board_matches,
        "missing_signals": [],
        "provenance": provenance,
        "detail": (
            f"Verified lk2nd {detected_version} banner ({', '.join(board_matches)}) "
            "with zero flash commands."
        ),
    }


def _extract_kernel_version(log_text: str) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    for pat in _LINUX_VERSION_PATTERNS:
        m = pat.search(log_text)
        if m:
            major = int(m.group(1))
            minor = int(m.group(2))
            patch = m.group(3)
            suffix = m.group(4) or ""
            ver_str = f"{major}.{minor}" + (f".{patch}" if patch is not None else "") + suffix
            return ver_str, (major, minor)
    return None, None


def verify_mainline_dmesg(
    log_text: Optional[str] = None,
    *,
    log_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Step 2 verifier: validate mainline Linux (6.19+/7.3+) version and required dmesg probes."""
    gate_name = "mainline_linux_dmesg"
    provenance: Optional[Dict[str, Any]] = None

    if log_text is None:
        if log_path is None or not str(log_path).strip():
            return {
                "gate": gate_name,
                "step": "2",
                "status": STATUS_STANDBY,
                "reason": STANDBY_MISSING_GATE_EVIDENCE,
                "passed": False,
                "detail": "No mainline dmesg log provided; pass --dmesg-log <path>.",
            }
        loaded_text, meta = _read_text_evidence(log_path)
        if loaded_text is None:
            assert meta is not None
            return {
                "gate": gate_name,
                "step": "2",
                "passed": False,
                **meta,
            }
        log_text = loaded_text
        provenance = meta

    kernel_str, kernel_tuple = _extract_kernel_version(log_text)
    kernel_ok = kernel_tuple is not None and kernel_tuple >= MIN_MAINLINE_KERNEL_VERSION

    lines = log_text.splitlines()
    drivers_found: Dict[str, List[str]] = {}
    drivers_missing: List[str] = []
    driver_probe_errors: Dict[str, List[str]] = {}

    for drv_name, pattern in REQUIRED_DMESG_DRIVERS.items():
        matched_lines = [ln.strip() for ln in lines if pattern.search(ln)]
        if not matched_lines:
            drivers_missing.append(drv_name)
            continue
        error_lines = [ln for ln in matched_lines if _PROBE_ERROR_RE.search(ln)]
        ok_lines = [ln for ln in matched_lines if not _PROBE_ERROR_RE.search(ln)]
        if ok_lines:
            drivers_found[drv_name] = ok_lines[:3]
        if error_lines:
            driver_probe_errors[drv_name] = error_lines[:3]
            if not ok_lines:
                drivers_missing.append(drv_name)

    passed = bool(kernel_ok and not drivers_missing)
    failure_reasons: List[str] = []
    if not kernel_ok:
        if kernel_str is None:
            failure_reasons.append("missing uname -r / Linux version (>= 6.19)")
        else:
            failure_reasons.append(f"kernel version {kernel_str} < 6.19")
    if drivers_missing:
        failure_reasons.append(f"missing/failed driver probe(s): {', '.join(drivers_missing)}")

    return {
        "gate": gate_name,
        "step": "2",
        "status": STATUS_OK if passed else STATUS_FAIL,
        "reason": "OK" if passed else FAIL_BOOT_VERIFICATION,
        "passed": passed,
        "kernel_version": kernel_str,
        "kernel_version_ok": kernel_ok,
        "min_kernel_version": f"{MIN_MAINLINE_KERNEL_VERSION[0]}.{MIN_MAINLINE_KERNEL_VERSION[1]}",
        "drivers_found": drivers_found,
        "drivers_missing": drivers_missing,
        "driver_probe_errors": driver_probe_errors,
        "provenance": provenance,
        "detail": (
            f"Verified mainline kernel {kernel_str} and all 4 required driver probes "
            "(pm8953, goodix, msm_drm_panel, wcn36xx)."
            if passed
            else f"Mainline dmesg verification failed: {'; '.join(failure_reasons)}."
        ),
    }


def _evaluate_health_marker(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val > 0
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _TRUTHY_STRINGS:
            return True
        if low in _FALSY_STRINGS or not low:
            return False
        return False
    if isinstance(val, Mapping):
        for sub_key in ("ok", "healthy", "present", "running", "active", "status", "http_status"):
            if sub_key in val:
                return _evaluate_health_marker(val[sub_key])
    return False


def _lookup_recovery_marker(
    snapshot: Mapping[str, Any],
    aliases: Sequence[str],
) -> Tuple[bool, Any]:
    sources: List[Mapping[str, Any]] = [snapshot]
    for nested_key in ("checks", "health", "services", "markers"):
        sub = snapshot.get(nested_key)
        if isinstance(sub, Mapping):
            sources.append(sub)

    for src in sources:
        for alias in aliases:
            if alias in src:
                return True, src[alias]
    return False, None


def verify_cold_reboot_recovery(
    snapshot: Optional[Mapping[str, Any]] = None,
    *,
    snapshot_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Step 3 verifier: validate cold-reboot recovery back to LineageOS 18.1."""
    gate_name = "cold_reboot_lineageos_recovery"
    provenance: Optional[Dict[str, Any]] = None

    if snapshot is None:
        if snapshot_path is None or not str(snapshot_path).strip():
            return {
                "gate": gate_name,
                "step": "3",
                "status": STATUS_STANDBY,
                "reason": STANDBY_MISSING_GATE_EVIDENCE,
                "passed": False,
                "detail": "No LineageOS recovery snapshot provided; pass --recovery-json <path>.",
            }
        loaded_text, meta = _read_text_evidence(snapshot_path)
        if loaded_text is None:
            assert meta is not None
            return {
                "gate": gate_name,
                "step": "3",
                "passed": False,
                **meta,
            }
        provenance = meta
        try:
            parsed = json.loads(loaded_text)
        except json.JSONDecodeError as exc:
            return {
                "gate": gate_name,
                "step": "3",
                "status": STATUS_FAIL,
                "reason": FAIL_BOOT_VERIFICATION,
                "passed": False,
                "provenance": provenance,
                "detail": f"Invalid JSON in recovery snapshot: {exc}",
            }
        if not isinstance(parsed, Mapping):
            return {
                "gate": gate_name,
                "step": "3",
                "status": STATUS_FAIL,
                "reason": FAIL_BOOT_VERIFICATION,
                "passed": False,
                "provenance": provenance,
                "detail": "Recovery snapshot JSON root must be an object.",
            }
        snapshot = parsed

    checks_passed: List[str] = []
    checks_failed: List[str] = []
    marker_results: Dict[str, Dict[str, Any]] = {}

    for marker_name, aliases in RECOVERY_MARKER_ALIASES.items():
        found, raw_val = _lookup_recovery_marker(snapshot, aliases)
        ok = found and _evaluate_health_marker(raw_val)
        marker_results[marker_name] = {
            "present": found,
            "healthy": ok,
            "value": raw_val,
        }
        if ok:
            checks_passed.append(marker_name)
        else:
            checks_failed.append(marker_name)

    manual_recovery = bool(snapshot.get("manual_recovery_required", False))
    if manual_recovery:
        checks_failed.append("zero_manual_recovery")

    passed = len(checks_failed) == 0
    return {
        "gate": gate_name,
        "step": "3",
        "status": STATUS_OK if passed else STATUS_FAIL,
        "reason": "OK" if passed else FAIL_BOOT_VERIFICATION,
        "passed": passed,
        "checks_passed": checks_passed,
        "checks_failed": checks_failed,
        "markers": marker_results,
        "manual_recovery_required": manual_recovery,
        "provenance": provenance,
        "detail": (
            "Verified clean cold-reboot recovery to LineageOS 18.1 "
            "(deck_watchdog.sh, /dev/diag, :8400 healthy with zero manual recovery)."
            if passed
            else f"Cold-reboot LineageOS recovery check failed: {', '.join(checks_failed)}."
        ),
    }


def evaluate_graduation_gates(
    *,
    lk2nd_log_path: Optional[Union[str, Path]] = None,
    dmesg_log_path: Optional[Union[str, Path]] = None,
    recovery_json_path: Optional[Union[str, Path]] = None,
    qmi_observation_path: Optional[Union[str, Path]] = None,
    allow_qmi_only_waiver: bool = False,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate all four gates in ``REAL_SIGNAL_VERIFICATION_PLAN`` offline."""
    gate1 = verify_lk2nd_banner(log_path=lk2nd_log_path)
    gate2 = verify_mainline_dmesg(log_path=dmesg_log_path)
    gate3 = verify_cold_reboot_recovery(snapshot_path=recovery_json_path)

    # Gate 4: delegate to existing evaluate_lte_parity
    gate4_name = "lte_parity_report"
    qmi_obs: Optional[Mapping[str, Any]] = None
    gate4_override: Optional[Dict[str, Any]] = None

    if qmi_observation_path is not None and str(qmi_observation_path).strip():
        qpath = Path(qmi_observation_path)
        if qpath.is_symlink():
            gate4_override = {
                "gate": gate4_name,
                "step": "4",
                "status": STATUS_FAIL,
                "reason": FAIL_UNSAFE_INPUT_PATH,
                "passed": False,
                "detail": f"Refusing symlinked QMI observation file: {qpath}",
            }
        elif not qpath.is_file():
            gate4_override = {
                "gate": gate4_name,
                "step": "4",
                "status": STATUS_STANDBY,
                "reason": STANDBY_MISSING_GATE_EVIDENCE,
                "passed": False,
                "detail": f"QMI observation file not found: {qpath}",
            }
        else:
            try:
                qmi_obs = load_qmi_observation_file(qpath)
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                gate4_override = {
                    "gate": gate4_name,
                    "step": "4",
                    "status": STATUS_FAIL,
                    "reason": FAIL_BOOT_VERIFICATION,
                    "passed": False,
                    "detail": f"Failed to load QMI observation JSON: {exc}",
                }

    if gate4_override is not None:
        gate4 = gate4_override
    else:
        parity_res = evaluate_lte_parity(
            observation=qmi_obs,
            allow_qmi_only_waiver=allow_qmi_only_waiver,
            endpoint_scan=endpoint_scan,
        )
        gate4 = {
            "gate": gate4_name,
            "step": "4",
            "status": parity_res["status"],
            "reason": parity_res["reason"],
            "passed": parity_res["status"] == STATUS_OK and bool(parity_res.get("graduation_allowed")),
            "verdict": parity_res["verdict"],
            "parity": parity_res,
            "detail": parity_res["detail"],
        }

    ordered_gates: List[Dict[str, Any]] = [gate1, gate2, gate3, gate4]
    gates_by_name: Dict[str, Dict[str, Any]] = {g["gate"]: g for g in ordered_gates}

    passed_gates = [g["gate"] for g in ordered_gates if g["status"] == STATUS_OK]
    failed_gates = [g["gate"] for g in ordered_gates if g["status"] == STATUS_FAIL]
    missing_gates = [g["gate"] for g in ordered_gates if g["status"] == STATUS_STANDBY]

    missing_gate_details = {
        g["gate"]: {
            "step": g["step"],
            "reason": g["reason"],
            "detail": g["detail"],
        }
        for g in ordered_gates
        if g["status"] == STATUS_STANDBY
    }

    if failed_gates:
        overall_status = STATUS_FAIL
        overall_reason = FAIL_BOOT_VERIFICATION
        graduation_ready = False
        detail = (
            f"Graduation blocked: {len(failed_gates)} gate(s) failed "
            f"({', '.join(failed_gates)})."
        )
    elif missing_gates:
        overall_status = STATUS_STANDBY
        overall_reason = STANDBY_GATES_INCOMPLETE
        graduation_ready = False
        detail = (
            f"Graduation standby: {len(missing_gates)} of 4 real-signal gate(s) "
            f"awaiting captured evidence ({', '.join(missing_gates)})."
        )
    else:
        overall_status = STATUS_OK
        overall_reason = "GRADUATION_GATES_PASSED"
        graduation_ready = True
        detail = (
            "All 4 REAL_SIGNAL_VERIFICATION_PLAN gates passed; ready for operator graduation sign-off."
        )

    return {
        "status": overall_status,
        "reason": overall_reason,
        "graduation_ready": graduation_ready,
        "plan_steps_total": len(REAL_SIGNAL_VERIFICATION_PLAN),
        "passed_gates": passed_gates,
        "failed_gates": failed_gates,
        "missing_gates": missing_gates,
        "missing_gate_details": missing_gate_details,
        "gates": gates_by_name,
        "detail": detail,
    }
