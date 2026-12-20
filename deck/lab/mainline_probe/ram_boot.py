"""Strictly non-destructive host RAM-boot harness for ``fastboot boot``.

Guardrails:
- ZERO FLASH WRITES: Refuses any ``fastboot flash``, ``fastboot erase``,
  ``fastboot format``, ``fastboot update``, ``fastboot flashing``,
  ``fastboot set_active``, ``fastboot oem``, or ``misc`` / ``recovery`` /
  ``modem`` / ``boot`` partition write command.
- OFFLINE SHA-256 VERIFICATION: Requires a verified 64-hex SHA-256 digest
  (explicitly supplied or loaded from a local ``.sha256`` manifest) before
  invoking ``fastboot boot``.
- ZERO-MOCK: Reports explicit ``STANDBY`` reason codes whenever ``fastboot``,
  an attached device, a local image, or a checksum is missing.
- NO SYMLINKS: Refuses symlinked images or checksum manifests.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import (
    FAIL_CHECKSUM_MISMATCH,
    FAIL_FASTBOOT_ERROR,
    FAIL_FORBIDDEN_COMMAND,
    FAIL_UNSAFE_IMAGE_PATH,
    STANDBY_CHECKSUM_MISSING,
    STANDBY_FASTBOOT_MISSING,
    STANDBY_IMAGE_MISSING,
    STANDBY_LK2ND_BANNER_MISSING,
    STANDBY_NO_DEVICE,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)

# Strictly allowed read-only or volatile-RAM fastboot subcommands.
ALLOWED_FASTBOOT_SUBCOMMANDS = frozenset({"devices", "getvar", "boot", "--version"})

# Explicitly forbidden destructive or persistent-flash fastboot subcommands/flags.
FORBIDDEN_FASTBOOT_TOKENS = frozenset(
    {
        "flash",
        "flashall",
        "flash:raw",
        "erase",
        "format",
        "update",
        "flashing",
        "set_active",
        "oem",
        "wipe",
        "-w",
    }
)

# Protected flash partitions that must never be written or erased by this harness.
PROTECTED_PARTITIONS = frozenset(
    {
        "boot",
        "recovery",
        "modem",
        "misc",
        "system",
        "vendor",
        "userdata",
        "aboot",
        "persist",
        "firmware",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HASH_CHUNK_BYTES = 65536
DEFAULT_LK2ND_GETVAR_KEYS: Tuple[str, ...] = (
    "version-bootloader",
    "product",
    "lk2nd",
    "version",
)


def has_symlink_in_path(path: Union[str, Path]) -> bool:
    """Return True if ``path`` or any ancestor directory component is a symlink.

    Inspects every lexical component of ``path`` before any ``Path.resolve()``
    call so symlinked parent directories cannot bypass no-symlink guardrails.
    """
    target = Path(path)
    for candidate in (target, *target.parents):
        # Skip root/current-dir markers that cannot meaningfully be symlinks
        if str(candidate) in ("", ".", "/"):
            continue
        if candidate.is_symlink():
            return True
    return False


class ForbiddenFastbootCommandError(ValueError):
    """Raised when a fastboot invocation attempts flash, erase, or partition writes."""


def validate_fastboot_argv(argv: Sequence[str]) -> Tuple[bool, str]:
    """Validate a fastboot argv list to enforce strictly non-destructive RAM-only use.

    Returns ``(True, "OK")`` if permitted, or ``(False, reason)`` if rejected.
    """
    if not argv or len(argv) < 2:
        return False, "fastboot command must include binary and subcommand"

    args = [str(a) for a in argv[1:]]

    # First pass: reject any forbidden destructive token anywhere in argv.
    for tok in args:
        low = tok.strip().lower()
        if low in FORBIDDEN_FASTBOOT_TOKENS:
            return False, f"Forbidden destructive fastboot token rejected: {tok!r}"
        if low.startswith("flash:") or low.startswith("erase:") or low.startswith("format:"):
            return False, f"Forbidden partition write/erase token rejected: {tok!r}"
        if low == "misc" or low.startswith("misc:") or low.endswith(":misc"):
            return False, f"Protected misc partition reference rejected: {tok!r}"

    # Parse optional leading flags (only -s <serial> is allowed before subcommand).
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        flag = args[idx]
        if flag == "--version":
            if idx != len(args) - 1:
                return False, "Unexpected arguments after --version"
            return True, "OK"
        if flag == "-s":
            if idx + 1 >= len(args) or not args[idx + 1].strip():
                return False, "Flag -s requires a non-empty device serial"
            idx += 2
            continue
        return False, f"Unsupported or unsafe fastboot flag rejected: {flag!r}"

    if idx >= len(args):
        return False, "Missing fastboot subcommand"

    subcmd = args[idx].strip().lower()
    tail = args[idx + 1 :]

    if subcmd not in ALLOWED_FASTBOOT_SUBCOMMANDS:
        return False, f"Fastboot subcommand not in RAM-only allowlist: {args[idx]!r}"

    if subcmd == "devices":
        if tail and tail != ["-l"]:
            return False, f"Unexpected arguments for 'fastboot devices': {tail!r}"
        return True, "OK"

    if subcmd == "getvar":
        if len(tail) != 1 or not tail[0].strip():
            return False, "'fastboot getvar' requires exactly one variable name"
        if tail[0].strip().lower() in FORBIDDEN_FASTBOOT_TOKENS:
            return False, f"Forbidden token in getvar: {tail[0]!r}"
        return True, "OK"

    if subcmd == "boot":
        if len(tail) != 1:
            return False, "'fastboot boot' requires exactly one local image path"
        target = tail[0].strip()
        if not target or target.startswith("-"):
            return False, f"Invalid image path for 'fastboot boot': {target!r}"
        if target.lower() in PROTECTED_PARTITIONS:
            return False, f"Protected partition name cannot be passed to 'fastboot boot': {target!r}"
        return True, "OK"

    return False, f"Unhandled fastboot subcommand: {subcmd!r}"


def compute_sha256_file(path: Union[str, Path]) -> str:
    """Compute lowercase SHA-256 hex digest of a regular, non-symlink file."""
    target = Path(path)
    if has_symlink_in_path(target):
        raise ValueError(f"Refusing to hash symlink or symlinked parent path: {target}")
    if not target.is_file():
        raise FileNotFoundError(f"Image file not found or not a regular file: {target}")

    digest = hashlib.sha256()
    with open(target, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def load_expected_sha256_from_manifest(
    manifest_path: Union[str, Path],
    image_name: str,
) -> Optional[str]:
    """Look up a 64-hex SHA-256 digest for ``image_name`` in a local ``.sha256`` file."""
    mpath = Path(manifest_path)
    if has_symlink_in_path(mpath) or not mpath.is_file():
        return None

    target_base = os.path.basename(image_name)
    matches: List[str] = []
    for raw_line in mpath.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, fname = parts[0], parts[1].lstrip("*")
        if fname.startswith("./"):
            fname = fname[2:]
        if os.path.basename(fname) == target_base and _SHA256_RE.match(digest):
            matches.append(digest.lower())

    if len(matches) != 1:
        return None
    return matches[0]


def verify_image_sha256(
    image_path: Union[str, Path],
    *,
    expected_sha256: Optional[str] = None,
    manifest_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Verify a local boot image against an expected SHA-256 digest offline."""
    target = Path(image_path)
    if has_symlink_in_path(target):
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_IMAGE_PATH,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": "Refusing symlinked image path or parent directory",
        }
    if manifest_path is not None and has_symlink_in_path(manifest_path):
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_IMAGE_PATH,
            "verified": False,
            "image_path": str(target),
            "manifest_path": str(manifest_path),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": "Refusing symlinked SHA-256 manifest path or parent directory",
        }
    if not target.is_file():
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_IMAGE_MISSING,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": f"Local prebuilt image not found: {target}",
        }

    resolved_expected: Optional[str] = None
    if expected_sha256 is not None and expected_sha256.strip():
        candidate = expected_sha256.strip()
        if not _SHA256_RE.match(candidate):
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_CHECKSUM_MISMATCH,
                "verified": False,
                "image_path": str(target),
                "expected_sha256": candidate,
                "actual_sha256": None,
                "detail": "Expected SHA-256 must be exactly 64 hexadecimal characters",
            }
        resolved_expected = candidate.lower()
    elif manifest_path is not None:
        resolved_expected = load_expected_sha256_from_manifest(manifest_path, target.name)

    if resolved_expected is None:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_CHECKSUM_MISSING,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": (
                "Offline SHA-256 verification required before fastboot boot; "
                "provide --expected-sha256 or a local --sha256-manifest."
            ),
        }

    actual = compute_sha256_file(target)
    if actual != resolved_expected:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_CHECKSUM_MISMATCH,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": resolved_expected,
            "actual_sha256": actual,
            "detail": f"SHA-256 mismatch: expected {resolved_expected}, got {actual}",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "verified": True,
        "image_path": str(target),
        "expected_sha256": resolved_expected,
        "actual_sha256": actual,
        "size_bytes": target.stat().st_size,
        "detail": "Local image SHA-256 verified offline",
    }


def detect_fastboot_devices(
    *,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Detect attached fastboot devices without writing to any partition."""
    target_serial = serial.strip() if serial and serial.strip() else None
    resolved_bin = shutil.which(fastboot_bin) if os.sep not in fastboot_bin else (
        fastboot_bin if os.path.isfile(fastboot_bin) and os.access(fastboot_bin, os.X_OK) else None
    )
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_FASTBOOT_MISSING,
            "fastboot_bin": None,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"fastboot binary not found in PATH: {fastboot_bin}",
        }

    argv = [resolved_bin, "devices"]
    ok, msg = validate_fastboot_argv(argv)
    if not ok:  # pragma: no cover - defensive guard
        raise ForbiddenFastbootCommandError(msg)

    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_DEVICE,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"fastboot devices check failed: {exc}",
        }

    devices: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[1].lower() == "fastboot":
            devices.append({"serial": parts[0], "mode": parts[1]})

    if target_serial is not None:
        matched = [dev for dev in devices if dev["serial"] == target_serial]
        if not matched:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_DEVICE,
                "fastboot_bin": resolved_bin,
                "devices": devices,
                "requested_serial": target_serial,
                "detail": (
                    f"Requested fastboot device serial {target_serial!r} not detected "
                    f"(found {len(devices)} attached fastboot device(s))"
                ),
            }
        return {
            "status": STATUS_OK,
            "reason": "OK",
            "fastboot_bin": resolved_bin,
            "devices": matched,
            "requested_serial": target_serial,
            "detail": f"Detected target fastboot device {target_serial!r}",
        }

    if not devices:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_DEVICE,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "requested_serial": None,
            "detail": "No device detected in fastboot mode",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "fastboot_bin": resolved_bin,
        "devices": devices,
        "requested_serial": None,
        "detail": f"Detected {len(devices)} fastboot device(s)",
    }


def _parse_getvar_output(key: str, stdout: str, stderr: str) -> Optional[str]:
    """Extract the value for ``key`` from ``fastboot getvar`` stdout/stderr."""
    combined = "\n".join(part for part in (stdout, stderr) if part)
    key_low = key.strip().lower()
    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith("finished.") or line.lower().startswith("okay"):
            continue
        if line.lower().startswith("failed"):
            continue
        if line.startswith("(bootloader)"):
            line = line[len("(bootloader)") :].strip()
        if ":" in line:
            lhs, rhs = line.split(":", 1)
            if lhs.strip().lower() == key_low:
                val = rhs.strip()
                if val:
                    return val
    return None


def capture_lk2nd_banner(
    *,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    poll_attempts: int = 5,
    poll_interval_s: float = 1.0,
    timeout_s: float = 10.0,
    getvar_keys: Sequence[str] = DEFAULT_LK2ND_GETVAR_KEYS,
    runner: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Poll ``fastboot devices`` for re-enumeration and query ``fastboot getvar`` banner fields."""
    attempts = max(1, int(poll_attempts))
    interval = max(0.0, float(poll_interval_s))
    sleeper = time.sleep if sleep_fn is None else sleep_fn

    last_dev_res: Dict[str, Any] = {}
    enumerated = False
    resolved_bin: Optional[str] = None
    attempts_used = 0

    for attempt in range(attempts):
        attempts_used = attempt + 1
        dev_res = detect_fastboot_devices(
            serial=serial,
            fastboot_bin=fastboot_bin,
            timeout_s=min(timeout_s, 10.0),
            runner=runner,
        )
        last_dev_res = dev_res
        if dev_res["reason"] == STANDBY_FASTBOOT_MISSING:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_FASTBOOT_MISSING,
                "enumerated": False,
                "poll_attempts_used": attempts_used,
                "banner_fields": {},
                "lk2nd_detected": False,
                "detail": dev_res["detail"],
            }
        if dev_res["status"] == STATUS_OK:
            enumerated = True
            resolved_bin = dev_res["fastboot_bin"]
            break
        if attempt + 1 < attempts and interval > 0:
            sleeper(interval)

    if not enumerated or not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_DEVICE,
            "enumerated": False,
            "poll_attempts_used": attempts_used,
            "devices": last_dev_res.get("devices", []),
            "banner_fields": {},
            "lk2nd_detected": False,
            "detail": (
                f"Device did not re-enumerate in fastboot mode after {attempts_used} poll attempt(s)"
            ),
        }

    exec_fn = subprocess.run if runner is None else runner
    banner_fields: Dict[str, str] = {}
    raw_responses: Dict[str, Dict[str, Any]] = {}
    commands_run: List[List[str]] = []
    target_serial = serial.strip() if serial and serial.strip() else None

    for key in getvar_keys:
        var_name = str(key).strip()
        if not var_name:
            continue
        argv: List[str] = [resolved_bin]
        if target_serial:
            argv.extend(["-s", target_serial])
        argv.extend(["getvar", var_name])
        ok, reason = validate_fastboot_argv(argv)
        if not ok:
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_FORBIDDEN_COMMAND,
                "enumerated": True,
                "poll_attempts_used": attempts_used,
                "banner_fields": banner_fields,
                "lk2nd_detected": False,
                "detail": reason,
            }
        commands_run.append(argv)
        try:
            proc = exec_fn(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raw_responses[var_name] = {"returncode": None, "error": str(exc)}
            continue

        out_txt = (proc.stdout or "").strip()
        err_txt = (proc.stderr or "").strip()
        raw_responses[var_name] = {
            "returncode": proc.returncode,
            "stdout": out_txt[:240],
            "stderr": err_txt[:240],
        }
        if proc.returncode == 0:
            parsed = _parse_getvar_output(var_name, out_txt, err_txt)
            if parsed is not None:
                banner_fields[var_name] = parsed

    if not banner_fields:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_LK2ND_BANNER_MISSING,
            "enumerated": True,
            "poll_attempts_used": attempts_used,
            "commands": commands_run,
            "banner_fields": {},
            "raw_getvar": raw_responses,
            "lk2nd_detected": False,
            "detail": (
                "Fastboot device re-enumerated but no bootloader banner fields were returned "
                "by 'fastboot getvar' (ZERO-MOCK: no synthetic banner generated)."
            ),
        }

    lk2nd_detected = any(
        "lk2nd" in k.lower() or "lk2nd" in v.lower()
        for k, v in banner_fields.items()
    )
    return {
        "status": STATUS_OK,
        "reason": "LK2ND_BANNER_VERIFIED",
        "enumerated": True,
        "poll_attempts_used": attempts_used,
        "commands": commands_run,
        "banner_fields": banner_fields,
        "raw_getvar": raw_responses,
        "lk2nd_detected": lk2nd_detected,
        "detail": (
            f"Captured {len(banner_fields)} fastboot getvar banner field(s) "
            f"(lk2nd_detected={lk2nd_detected})"
        ),
    }


def run_ram_boot(
    *,
    image_path: Optional[Union[str, Path]] = None,
    expected_sha256: Optional[str] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    dry_run: bool = False,
    timeout_s: float = 30.0,
    verify_banner: bool = False,
    poll_attempts: int = 5,
    poll_interval_s: float = 1.0,
    getvar_keys: Sequence[str] = DEFAULT_LK2ND_GETVAR_KEYS,
    runner: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Verify image SHA-256 offline and invoke ``fastboot boot <image>`` in RAM only.

    Never executes ``fastboot flash``, ``fastboot erase``, or any partition write.
    Returns explicit ``STANDBY`` with zero synthetic output if image, checksum,
    ``fastboot``, or device is missing.
    """
    if image_path is None or not str(image_path).strip():
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_IMAGE_MISSING,
            "executed": False,
            "command": None,
            "sha256": None,
            "detail": (
                "No local prebuilt image provided (e.g. lk2nd-msm8953.img). "
                "Never commit prebuilt images to Git."
            ),
        }

    checksum_res = verify_image_sha256(
        image_path,
        expected_sha256=expected_sha256,
        manifest_path=manifest_path,
    )
    if not checksum_res["verified"]:
        return {
            "status": checksum_res["status"],
            "reason": checksum_res["reason"],
            "executed": False,
            "command": None,
            "sha256": checksum_res,
            "detail": checksum_res["detail"],
        }

    # Build strictly non-destructive RAM-boot command
    argv: List[str] = [fastboot_bin]
    if serial:
        argv.extend(["-s", serial.strip()])
    argv.extend(["boot", str(Path(image_path).resolve())])

    allowed, reason = validate_fastboot_argv(argv)
    if not allowed:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FORBIDDEN_COMMAND,
            "executed": False,
            "command": argv,
            "sha256": checksum_res,
            "detail": reason,
        }

    if dry_run:
        return {
            "status": STATUS_OK,
            "reason": "DRY_RUN_VERIFIED",
            "executed": False,
            "command": argv,
            "sha256": checksum_res,
            "detail": "Offline SHA-256 and RAM-only command guard passed (dry-run; fastboot not invoked)",
        }

    dev_res = detect_fastboot_devices(
        serial=serial,
        fastboot_bin=fastboot_bin,
        timeout_s=min(timeout_s, 10.0),
        runner=runner,
    )
    if dev_res["status"] != STATUS_OK:
        return {
            "status": dev_res["status"],
            "reason": dev_res["reason"],
            "executed": False,
            "command": argv,
            "sha256": checksum_res,
            "devices": dev_res.get("devices", []),
            "detail": dev_res["detail"],
        }

    resolved_bin = dev_res["fastboot_bin"]
    exec_argv = [resolved_bin] + argv[1:]
    allowed_exec, reason_exec = validate_fastboot_argv(exec_argv)
    if not allowed_exec:  # pragma: no cover - defensive guard
        raise ForbiddenFastbootCommandError(reason_exec)

    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            exec_argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "command": exec_argv,
            "sha256": checksum_res,
            "detail": f"fastboot boot execution failed: {exc}",
        }

    if proc.returncode != 0:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "returncode": proc.returncode,
            "command": exec_argv,
            "sha256": checksum_res,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
            "detail": f"fastboot boot exited with code {proc.returncode}",
        }

    result: Dict[str, Any] = {
        "status": STATUS_OK,
        "reason": "RAM_BOOT_DISPATCHED",
        "executed": True,
        "returncode": 0,
        "command": exec_argv,
        "sha256": checksum_res,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "detail": (
            "fastboot boot completed from volatile RAM with zero flash writes; "
            "cold reboot will restore LineageOS 18.1 automatically."
        ),
    }

    if verify_banner:
        banner_res = capture_lk2nd_banner(
            serial=serial,
            fastboot_bin=fastboot_bin,
            poll_attempts=poll_attempts,
            poll_interval_s=poll_interval_s,
            timeout_s=min(timeout_s, 10.0),
            getvar_keys=getvar_keys,
            runner=runner,
            sleep_fn=sleep_fn,
        )
        result["lk2nd_banner"] = banner_res
        result["status"] = banner_res["status"]
        result["reason"] = banner_res["reason"]
        result["detail"] = banner_res["detail"]

    return result
