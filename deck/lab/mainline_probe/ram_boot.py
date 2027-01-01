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
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import (
    FAIL_AMBIGUOUS_DEVICE,
    FAIL_CHECKSUM_MISMATCH,
    FAIL_DEVICE_SERIAL_MISMATCH,
    FAIL_FASTBOOT_ERROR,
    FAIL_FORBIDDEN_COMMAND,
    FAIL_UNSAFE_IMAGE_PATH,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    STANDBY_CHECKSUM_MISSING,
    STANDBY_FASTBOOT_MISSING,
    STANDBY_IMAGE_MISSING,
    STANDBY_NO_DEVICE,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
    UnsafeFilePathError,
    open_regular_file_stream,
    read_regular_file_text_with_status,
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
DEFAULT_MAX_IMAGE_BYTES = 128 * 1024 * 1024  # 128 MiB ceiling for boot images


class ForbiddenFastbootCommandError(ValueError):
    """Raised when a fastboot invocation attempts flash, erase, or partition writes."""


class UnsafeManifestPathError(ValueError):
    """Raised when a SHA-256 manifest path is a symlink or otherwise unsafe."""


def _is_valid_fastboot_serial(token: str) -> bool:
    """Return True if ``token`` is a safe, non-flag fastboot device serial."""
    if not token or token.startswith("-"):
        return False
    return not any(ch.isspace() or not ch.isprintable() for ch in token)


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

    # Parse optional leading flags (only a single -s <serial> is allowed before subcommand).
    idx = 0
    seen_serial = False
    while idx < len(args) and args[idx].startswith("-"):
        flag = args[idx]
        if flag == "--version":
            if idx != len(args) - 1:
                return False, "Unexpected arguments after --version"
            return True, "OK"
        if flag == "-s":
            if seen_serial:
                return False, "Duplicate -s device serial flag rejected"
            if idx + 1 >= len(args):
                return False, "Flag -s requires a non-empty device serial"
            serial_tok = args[idx + 1]
            if not _is_valid_fastboot_serial(serial_tok):
                return False, f"Invalid fastboot device serial rejected: {serial_tok!r}"
            seen_serial = True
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


def _hash_stream(
    fh: Any,
    *,
    max_bytes: Optional[int],
    path_str: str,
) -> str:
    """Stream-hash a binary file object in 64 KiB chunks while enforcing ``max_bytes``."""
    digest = hashlib.sha256()
    total_read = 0
    while True:
        if max_bytes is not None:
            remaining = max_bytes - total_read
            to_read = min(_HASH_CHUNK_BYTES, remaining + 1)
        else:
            to_read = _HASH_CHUNK_BYTES
        chunk = fh.read(to_read)
        if not chunk:
            break
        total_read += len(chunk)
        if max_bytes is not None and total_read > max_bytes:
            raise ValueError(
                f"Image exceeds maximum allowed size ({max_bytes} bytes): {path_str}"
            )
        digest.update(chunk)
    return digest.hexdigest().lower()


def compute_sha256_file(
    path: Union[str, Path],
    *,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> str:
    """Compute lowercase SHA-256 hex digest of a regular, non-symlink file."""
    target = Path(path)
    with open_regular_file_stream(target, max_bytes=max_bytes) as (fh, _st):
        return _hash_stream(fh, max_bytes=max_bytes, path_str=str(target))


def load_expected_sha256_from_manifest(
    manifest_path: Union[str, Path],
    image_name: str,
) -> Optional[str]:
    """Look up a 64-hex SHA-256 digest for ``image_name`` in a local ``.sha256`` file."""
    mpath = Path(manifest_path)
    read_res = read_regular_file_text_with_status(mpath)
    if read_res.status == FILE_READ_MISSING:
        return None
    if read_res.status == FILE_READ_UNSAFE_PATH:
        raise UnsafeManifestPathError(
            f"Unsafe SHA-256 manifest path: {read_res.reason}"
        )
    if read_res.status != FILE_READ_OK or read_res.text is None:
        raise ValueError(
            f"Unable to read SHA-256 manifest {mpath}: {read_res.reason}"
        )

    target_base = os.path.basename(image_name)
    matches: List[str] = []
    for raw_line in read_res.text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0], parts[1].lstrip("*")
        if fname.startswith("./"):
            fname = fname[2:]
        if os.path.basename(fname) != target_base:
            continue
        if not _SHA256_RE.match(digest):
            raise ValueError(
                f"Malformed SHA-256 digest for {target_base} in {mpath}: {digest!r}"
            )
        matches.append(digest.lower())

    if len(matches) == 0:
        return None
    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous SHA-256 manifest: found {len(matches)} entries for {target_base} in {mpath}"
        )
    return matches[0]


def verify_image_sha256(
    image_path: Union[str, Path],
    *,
    expected_sha256: Optional[str] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> Dict[str, Any]:
    """Verify a local boot image against an expected SHA-256 digest offline."""
    target = Path(image_path)
    try:
        with open_regular_file_stream(target, max_bytes=max_image_bytes) as (fh, st):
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
                try:
                    resolved_expected = load_expected_sha256_from_manifest(
                        manifest_path, target.name
                    )
                except UnsafeManifestPathError as exc:
                    return {
                        "status": STATUS_FAIL,
                        "reason": FAIL_UNSAFE_IMAGE_PATH,
                        "verified": False,
                        "image_path": str(target),
                        "expected_sha256": None,
                        "actual_sha256": None,
                        "detail": str(exc),
                    }
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    return {
                        "status": STATUS_FAIL,
                        "reason": FAIL_CHECKSUM_MISMATCH,
                        "verified": False,
                        "image_path": str(target),
                        "expected_sha256": None,
                        "actual_sha256": None,
                        "detail": f"Unable to load SHA-256 manifest {manifest_path}: {exc}",
                    }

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

            try:
                actual = _hash_stream(fh, max_bytes=max_image_bytes, path_str=str(target))
            except (OSError, ValueError) as exc:
                return {
                    "status": STATUS_FAIL,
                    "reason": FAIL_UNSAFE_IMAGE_PATH,
                    "verified": False,
                    "image_path": str(target),
                    "expected_sha256": resolved_expected,
                    "actual_sha256": None,
                    "detail": f"Unable to read local image {target}: {exc}",
                }
            size_bytes = st.st_size
    except FileNotFoundError:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_IMAGE_MISSING,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": f"Local prebuilt image not found: {target}",
        }
    except (UnsafeFilePathError, OSError, ValueError) as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_IMAGE_PATH,
            "verified": False,
            "image_path": str(target),
            "expected_sha256": None,
            "actual_sha256": None,
            "detail": f"Unable to read local image {target}: {exc}",
        }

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
        "size_bytes": size_bytes,
        "detail": "Local image SHA-256 verified offline",
    }


def detect_fastboot_devices(
    *,
    fastboot_bin: str = "fastboot",
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Detect attached fastboot devices without writing to any partition."""
    resolved_bin = shutil.which(fastboot_bin) if os.sep not in fastboot_bin else (
        fastboot_bin if os.path.isfile(fastboot_bin) and os.access(fastboot_bin, os.X_OK) else None
    )
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_FASTBOOT_MISSING,
            "fastboot_bin": None,
            "devices": [],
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
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "detail": f"fastboot devices check failed: {exc}",
        }

    if proc.returncode != 0:
        stdout_text = (proc.stdout or "").strip()
        stderr_text = (proc.stderr or "").strip()
        detail = f"fastboot devices exited with code {proc.returncode}"
        if stderr_text:
            detail = f"{detail}: {stderr_text}"
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "detail": detail,
        }

    devices: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[1].lower() == "fastboot":
            devices.append({"serial": parts[0], "mode": parts[1]})

    if not devices:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_DEVICE,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "detail": "No device detected in fastboot mode",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "fastboot_bin": resolved_bin,
        "devices": devices,
        "detail": f"Detected {len(devices)} fastboot device(s)",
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
    runner: Optional[Callable[..., Any]] = None,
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

    resolved_image = str(Path(image_path).resolve())

    # Build strictly non-destructive RAM-boot command
    argv: List[str] = [fastboot_bin]
    requested_serial: Optional[str] = None
    if serial is not None:
        requested_serial = serial.strip()
        argv.extend(["-s", requested_serial])
    argv.extend(["boot", resolved_image])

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
        fastboot_bin=fastboot_bin,
        timeout_s=min(timeout_s, 10.0),
        runner=runner,
    )
    if dev_res["status"] != STATUS_OK:
        res: Dict[str, Any] = {
            "status": dev_res["status"],
            "reason": dev_res["reason"],
            "executed": False,
            "command": argv,
            "sha256": checksum_res,
            "devices": dev_res.get("devices", []),
            "detail": dev_res["detail"],
        }
        for key in ("returncode", "stdout", "stderr"):
            if key in dev_res:
                res[key] = dev_res[key]
        return res

    devices = dev_res.get("devices", [])
    detected_serials = [
        d["serial"] for d in devices if isinstance(d, dict) and isinstance(d.get("serial"), str)
    ]

    resolved_bin = dev_res["fastboot_bin"]
    if requested_serial is None:
        if len(devices) == 0:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_DEVICE,
                "executed": False,
                "command": argv,
                "sha256": checksum_res,
                "devices": devices,
                "detail": "No device detected in fastboot mode",
            }
        if len(devices) > 1:
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_AMBIGUOUS_DEVICE,
                "executed": False,
                "command": argv,
                "sha256": checksum_res,
                "devices": devices,
                "detail": (
                    f"Multiple fastboot devices detected ({len(devices)}); "
                    "pass --serial to select a specific target."
                ),
            }
        exec_argv = [resolved_bin, "-s", devices[0]["serial"], "boot", resolved_image]
    else:
        if requested_serial not in detected_serials:
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_DEVICE_SERIAL_MISMATCH,
                "executed": False,
                "command": argv,
                "sha256": checksum_res,
                "devices": devices,
                "detail": (
                    f"Requested fastboot device serial {requested_serial!r} not found "
                    f"among detected devices: {detected_serials}"
                ),
            }
        exec_argv = [resolved_bin] + argv[1:]

    allowed_exec, reason_exec = validate_fastboot_argv(exec_argv)
    if not allowed_exec:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FORBIDDEN_COMMAND,
            "executed": False,
            "command": exec_argv,
            "sha256": checksum_res,
            "devices": devices,
            "detail": reason_exec,
        }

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

    return {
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
