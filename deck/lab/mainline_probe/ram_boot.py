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

import errno
import hashlib
import math
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import (
    FAIL_ADB_ERROR,
    FAIL_CHECKSUM_MISMATCH,
    FAIL_FASTBOOT_ERROR,
    FAIL_FORBIDDEN_COMMAND,
    FAIL_LK2ND_BANNER_MISSING,
    FAIL_STAGE1_REENUM_TIMEOUT,
    FAIL_STAGE2_CAPTURE_TIMEOUT,
    FAIL_STAGE2_LOG_CAPTURE_ERROR,
    FAIL_STAGE2_SIGNAL_INCOMPLETE,
    FAIL_STAGE3_ROLLBACK_TIMEOUT,
    FAIL_STAGE3_ROLLBACK_UNHEALTHY,
    FAIL_UNSAFE_IMAGE_PATH,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    STANDBY_ADB_MISSING,
    STANDBY_CHECKSUM_MISSING,
    STANDBY_FASTBOOT_MISSING,
    STANDBY_IMAGE_MISSING,
    STANDBY_NO_DEVICE,
    STANDBY_PRIOR_STAGE_HALTED,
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
_PORT_8400_RE = re.compile(r":8400(?:\s|$)")
_UNAME_LINUX_VERSION_RE = re.compile(r"Linux version\s+([^\s]+)")
_HASH_CHUNK_BYTES = 65536
DEFAULT_MAX_IMAGE_BYTES = 128 * 1024 * 1024  # 128 MiB ceiling for boot images
DEFAULT_MAX_DMESG_BYTES = 256 * 1024  # 256 KiB ceiling for captured dmesg buffer
DEFAULT_DMESG_EXCERPT_BYTES = 8192
DEFAULT_STAGE1_TIMEOUT_S = 30.0
DEFAULT_STAGE2_TIMEOUT_S = 60.0
DEFAULT_STAGE3_TIMEOUT_S = 120.0
DEFAULT_POLL_INTERVAL_S = 1.0
DEFAULT_MAX_POLL_ATTEMPTS = 300
DEFAULT_LK2ND_GETVAR = "version-bootloader"
REQUIRED_STAGE2_SUBSYSTEMS: Tuple[str, ...] = ("pm8953", "goodix", "msm", "wcn36xx")

# Strictly allowlisted read-only adb shell probes for Steps 2 and 3.
ALLOWED_ADB_SHELL_COMMANDS = frozenset(
    {
        ("uname", "-r"),
        ("dmesg",),
        ("getprop", "ro.lineage.version"),
        ("pgrep", "-f", "deck_watchdog.sh"),
        ("ls", "-l", "/dev/diag"),
        ("ss", "-ltn"),
        ("netstat", "-ltn"),
    }
)


class ForbiddenFastbootCommandError(ValueError):
    """Raised when a fastboot invocation attempts flash, erase, or partition writes."""


class ForbiddenAdbCommandError(ValueError):
    """Raised when an adb invocation is outside the read-only probe allowlist."""


class UnsafeManifestPathError(ValueError):
    """Raised when a SHA-256 manifest path is a symlink or otherwise unsafe."""


def check_no_symlink_components(path: Union[str, Path]) -> None:
    """Reject symlinks in any ancestor directory or leaf component before path resolution.

    Uses ``os.lstat`` only (never ``Path.stat`` or ``Path.resolve``). Missing
    non-symlink path components return cleanly so callers preserve ``FileNotFoundError``
    / ``STANDBY_*_MISSING`` semantics.
    """
    raw_str = os.fspath(path)
    if not raw_str:
        return

    if os.path.isabs(raw_str):
        cur = os.path.sep
        parts = [seg for seg in raw_str.split(os.path.sep) if seg and seg != "."]
    else:
        cwd = os.getcwd()
        cur = os.path.sep
        for seg in [s for s in cwd.split(os.path.sep) if s and s != "."]:
            cur = os.path.join(cur, seg)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                return
            except OSError as exc:
                if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise UnsafeFilePathError(
                        f"Unsafe ancestor component {cur!r} in path {raw_str!r}: {exc}"
                    ) from exc
                raise
            if stat.S_ISLNK(st.st_mode):
                raise UnsafeFilePathError(
                    f"Refusing symlink ancestor directory {cur!r} in path {raw_str!r}"
                )
        parts = [seg for seg in raw_str.split(os.path.sep) if seg and seg != "."]

    for seg in parts:
        if seg == "..":
            cur = os.path.dirname(cur)
            continue
        cur = os.path.join(cur, seg)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                raise UnsafeFilePathError(
                    f"Unsafe path component {cur!r} in path {raw_str!r}: {exc}"
                ) from exc
            raise
        if stat.S_ISLNK(st.st_mode):
            raise UnsafeFilePathError(
                f"Refusing symlink component {cur!r} in path {raw_str!r}"
            )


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
    check_no_symlink_components(target)
    with open_regular_file_stream(target, max_bytes=max_bytes) as (fh, _st):
        return _hash_stream(fh, max_bytes=max_bytes, path_str=str(target))


def load_expected_sha256_from_manifest(
    manifest_path: Union[str, Path],
    image_name: str,
) -> Optional[str]:
    """Look up a 64-hex SHA-256 digest for ``image_name`` in a local ``.sha256`` file."""
    mpath = Path(manifest_path)
    try:
        check_no_symlink_components(mpath)
    except UnsafeFilePathError as exc:
        raise UnsafeManifestPathError(f"Unsafe SHA-256 manifest path: {exc}") from exc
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
        check_no_symlink_components(target)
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
    serial: Optional[str] = None,
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Detect attached fastboot devices without writing to any partition."""
    resolved_bin = shutil.which(fastboot_bin) if os.sep not in fastboot_bin else (
        fastboot_bin if os.path.isfile(fastboot_bin) and os.access(fastboot_bin, os.X_OK) else None
    )
    target_serial = serial.strip() if isinstance(serial, str) and serial.strip() else None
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
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "fastboot_bin": resolved_bin,
            "devices": [],
            "requested_serial": target_serial,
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
            "requested_serial": target_serial,
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "detail": detail,
        }

    all_devices: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[1].lower() == "fastboot":
            all_devices.append({"serial": parts[0], "mode": parts[1]})

    if target_serial is not None:
        devices = [d for d in all_devices if d["serial"] == target_serial]
        if not devices:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_DEVICE,
                "fastboot_bin": resolved_bin,
                "devices": [],
                "attached_devices": all_devices,
                "requested_serial": target_serial,
                "detail": (
                    f"Target fastboot device serial {target_serial!r} not found "
                    f"({len(all_devices)} other fastboot device(s) attached)"
                ),
            }
        return {
            "status": STATUS_OK,
            "reason": "OK",
            "fastboot_bin": resolved_bin,
            "devices": devices,
            "requested_serial": target_serial,
            "detail": f"Detected target fastboot device {target_serial}",
        }

    if not all_devices:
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
        "devices": all_devices,
        "requested_serial": None,
        "detail": f"Detected {len(all_devices)} fastboot device(s)",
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
        fastboot_bin=fastboot_bin,
        serial=serial,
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


def _resolve_executable(binary: str) -> Optional[str]:
    if not binary or not str(binary).strip():
        return None
    if os.sep not in binary:
        return shutil.which(binary)
    return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None


def validate_adb_argv(argv: Sequence[str]) -> Tuple[bool, str]:
    """Validate an adb argv list to enforce strictly read-only verification probes."""
    if not argv or len(argv) < 2:
        return False, "adb command must include binary and subcommand"

    args = [str(a) for a in argv[1:]]
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        flag = args[idx]
        if flag == "-s":
            if idx + 1 >= len(args) or not args[idx + 1].strip() or args[idx + 1].strip().startswith("-"):
                return False, "Flag -s requires a valid non-empty device serial"
            idx += 2
            continue
        return False, f"Unsupported or unsafe adb flag rejected: {flag!r}"

    if idx >= len(args):
        return False, "Missing adb subcommand"

    subcmd = args[idx].strip().lower()
    tail = tuple(args[idx + 1 :])

    if subcmd == "devices":
        if tail and tail != ("-l",):
            return False, f"Unexpected arguments for 'adb devices': {list(tail)!r}"
        return True, "OK"

    if subcmd == "shell":
        if tail in ALLOWED_ADB_SHELL_COMMANDS:
            return True, "OK"
        return False, f"adb shell command not in read-only allowlist: {list(tail)!r}"

    return False, f"adb subcommand not in read-only allowlist: {args[idx]!r}"


def detect_adb_devices(
    *,
    adb_bin: str = "adb",
    serial: Optional[str] = None,
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Detect attached adb devices in 'device' state without modifying the device."""
    resolved_bin = _resolve_executable(adb_bin)
    target_serial = serial.strip() if isinstance(serial, str) and serial.strip() else None
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_ADB_MISSING,
            "adb_bin": None,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"adb binary not found in PATH: {adb_bin}",
        }

    argv = [resolved_bin, "devices"]
    ok, msg = validate_adb_argv(argv)
    if not ok:  # pragma: no cover - defensive guard
        raise ForbiddenAdbCommandError(msg)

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
            "reason": FAIL_ADB_ERROR,
            "adb_bin": resolved_bin,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"adb devices check failed: {exc}",
        }

    if proc.returncode != 0:
        stderr_text = (proc.stderr or "").strip()
        stdout_text = (proc.stdout or "").strip()
        detail = f"adb devices exited with code {proc.returncode}"
        if stderr_text:
            detail = f"{detail}: {stderr_text}"
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_ADB_ERROR,
            "adb_bin": resolved_bin,
            "devices": [],
            "requested_serial": target_serial,
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "detail": detail,
        }

    all_devices: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("list of devices"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[1].lower() == "device":
            all_devices.append({"serial": parts[0], "mode": parts[1]})

    if target_serial is not None:
        devices = [d for d in all_devices if d["serial"] == target_serial]
        if not devices:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_DEVICE,
                "adb_bin": resolved_bin,
                "devices": [],
                "attached_devices": all_devices,
                "requested_serial": target_serial,
                "detail": (
                    f"Target adb device serial {target_serial!r} not ready "
                    f"({len(all_devices)} other adb device(s) attached)"
                ),
            }
        return {
            "status": STATUS_OK,
            "reason": "OK",
            "adb_bin": resolved_bin,
            "devices": devices,
            "requested_serial": target_serial,
            "detail": f"Detected target adb device {target_serial}",
        }

    if not all_devices:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_DEVICE,
            "adb_bin": resolved_bin,
            "devices": [],
            "requested_serial": None,
            "detail": "No device detected in adb mode",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "adb_bin": resolved_bin,
        "devices": all_devices,
        "requested_serial": None,
        "detail": f"Detected {len(all_devices)} adb device(s)",
    }


def _run_adb_shell_readonly(
    adb_bin: str,
    shell_args: Sequence[str],
    *,
    serial: Optional[str] = None,
    timeout_s: float = 15.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    argv: List[str] = [adb_bin]
    if serial:
        argv.extend(["-s", serial])
    argv.append("shell")
    argv.extend(str(a) for a in shell_args)
    ok, reason = validate_adb_argv(argv)
    if not ok:
        raise ForbiddenAdbCommandError(reason)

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
            "ok": False,
            "command": argv,
            "returncode": None,
            "stdout": "",
            "stderr": str(exc),
            "error": str(exc),
        }

    return {
        "ok": proc.returncode == 0,
        "command": argv,
        "returncode": proc.returncode,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
        "error": None if proc.returncode == 0 else f"exited with code {proc.returncode}",
    }


def _read_serial_console_once(
    console_path: Union[str, Path],
    *,
    max_bytes: int,
    serial_reader: Optional[Callable[[str, int], bytes]] = None,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Read up to ``max_bytes`` from a serial console device without blocking."""
    path_str = os.fspath(console_path)
    if serial_reader is not None:
        try:
            raw = serial_reader(path_str, max_bytes)
            return raw[:max_bytes], None
        except OSError as exc:
            return None, str(exc)

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, flags)
    except FileNotFoundError:
        return b"", None
    except OSError as exc:
        return None, str(exc)

    try:
        chunks: List[bytes] = []
        total = 0
        while total < max_bytes:
            try:
                chunk = os.read(fd, min(4096, max_bytes - total))
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                return None, str(exc)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _cap_utf8_text(text: str, max_bytes: int) -> Tuple[str, int, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, len(raw), False
    clipped = raw[:max_bytes]
    return clipped.decode("utf-8", errors="replace"), len(clipped), True


def _sanitize_non_negative_float(value: float, default: float) -> float:
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(fval) or fval < 0.0:
        return default
    return fval


def _sanitize_positive_int(value: int, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        ival = int(value)
    except (TypeError, ValueError):
        return default
    return ival if ival > 0 else default


def _not_run_stage(step: str, name: str, *, reason: str, detail: str) -> Dict[str, Any]:
    return {
        "step": step,
        "name": name,
        "status": STATUS_STANDBY,
        "reason": reason,
        "executed": False,
        "detail": detail,
    }


def run_verify_mainline_pipeline(
    *,
    lk2nd_image_path: Optional[Union[str, Path]] = None,
    lk2nd_expected_sha256: Optional[str] = None,
    lk2nd_manifest_path: Optional[Union[str, Path]] = None,
    kernel_image_path: Optional[Union[str, Path]] = None,
    kernel_expected_sha256: Optional[str] = None,
    kernel_manifest_path: Optional[Union[str, Path]] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    adb_bin: str = "adb",
    serial_console_path: Optional[Union[str, Path]] = None,
    lk2nd_getvar: str = DEFAULT_LK2ND_GETVAR,
    dry_run: bool = False,
    stage1_timeout_s: float = DEFAULT_STAGE1_TIMEOUT_S,
    stage2_timeout_s: float = DEFAULT_STAGE2_TIMEOUT_S,
    stage3_timeout_s: float = DEFAULT_STAGE3_TIMEOUT_S,
    command_timeout_s: float = 30.0,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    max_poll_attempts: int = DEFAULT_MAX_POLL_ATTEMPTS,
    max_dmesg_bytes: int = DEFAULT_MAX_DMESG_BYTES,
    runner: Optional[Callable[..., Any]] = None,
    serial_reader: Optional[Callable[[str, int], bytes]] = None,
    clock: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Run the stateful two-stage TB-X704V mainline verification pipeline (Steps 1-3).

    State transitions:
    0. Pre-flight (offline): validate ancestor symlinks, SHA-256 checksums, and
       non-destructive fastboot command lists for BOTH stage-1 (lk2nd) and
       stage-2 (Linux 7.3.0) images before any USB command is issued.
    1. Stage 1 (lk2nd_ram_boot_banner): ``fastboot boot <lk2nd>``, poll
       ``fastboot devices`` (filtered by ``serial``) for re-enumeration, and
       invoke ``fastboot getvar`` to verify the ``lk2nd`` banner.
    2. Stage 2 (mainline_linux_dmesg): ``fastboot boot <kernel>``, poll for
       read-only ``adb`` or serial console availability, capture ``uname -r``
       and bounded ``dmesg``, and verify ``7.3.0`` + ``pm8953``, ``goodix``,
       ``msm``, and ``wcn36xx``.
    3. Stage 3 (cold_reboot_lineageos_recovery): poll ``adb`` for LineageOS
       ``18.1`` recovery and verify ``deck_watchdog.sh``, ``/dev/diag``, and
       ``:8400``.
    """
    target_serial = serial.strip() if isinstance(serial, str) and serial.strip() else None
    now_fn = time.monotonic if clock is None else clock
    sleep_fn = time.sleep if sleep is None else sleep
    s1_timeout = _sanitize_non_negative_float(stage1_timeout_s, DEFAULT_STAGE1_TIMEOUT_S)
    s2_timeout = _sanitize_non_negative_float(stage2_timeout_s, DEFAULT_STAGE2_TIMEOUT_S)
    s3_timeout = _sanitize_non_negative_float(stage3_timeout_s, DEFAULT_STAGE3_TIMEOUT_S)
    cmd_timeout = _sanitize_non_negative_float(command_timeout_s, 30.0)
    poll_interval = _sanitize_non_negative_float(poll_interval_s, DEFAULT_POLL_INTERVAL_S)
    poll_cap = _sanitize_positive_int(max_poll_attempts, DEFAULT_MAX_POLL_ATTEMPTS)
    dmesg_cap = _sanitize_positive_int(max_dmesg_bytes, DEFAULT_MAX_DMESG_BYTES)

    stages: Dict[str, Any] = {
        "stage1_lk2nd": _not_run_stage(
            "1",
            "lk2nd_ram_boot_banner",
            reason=STANDBY_PRIOR_STAGE_HALTED,
            detail="Stage 1 not executed.",
        ),
        "stage2_mainline_linux": _not_run_stage(
            "2",
            "mainline_linux_dmesg",
            reason=STANDBY_PRIOR_STAGE_HALTED,
            detail="Stage 2 not executed.",
        ),
        "stage3_lineageos_rollback": _not_run_stage(
            "3",
            "cold_reboot_lineageos_recovery",
            reason=STANDBY_PRIOR_STAGE_HALTED,
            detail="Stage 3 not executed.",
        ),
    }
    completed_stages: List[str] = []

    def _build_bundle(
        *,
        status: str,
        reason: str,
        halted_stage: Optional[str],
        preflight: Dict[str, Any],
        detail: str,
    ) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "pipeline": "verify-mainline",
            "status": status,
            "reason": reason,
            "dry_run": bool(dry_run),
            "serial": target_serial,
            "halted_stage": halted_stage,
            "completed_stages": list(completed_stages),
            "preflight": preflight,
            "stages": stages,
            "detail": detail,
        }

    # --- Phase 0: Offline pre-flight for BOTH images ---
    eff_s1_manifest = lk2nd_manifest_path if lk2nd_manifest_path is not None else manifest_path
    eff_s2_manifest = kernel_manifest_path if kernel_manifest_path is not None else manifest_path

    if lk2nd_image_path is None or not str(lk2nd_image_path).strip():
        s1_check: Dict[str, Any] = {
            "status": STATUS_STANDBY,
            "reason": STANDBY_IMAGE_MISSING,
            "verified": False,
            "image_path": None,
            "detail": "Stage-1 lk2nd image path is required (--lk2nd-image).",
        }
    else:
        s1_check = verify_image_sha256(
            lk2nd_image_path,
            expected_sha256=lk2nd_expected_sha256,
            manifest_path=eff_s1_manifest,
        )

    if kernel_image_path is None or not str(kernel_image_path).strip():
        s2_check: Dict[str, Any] = {
            "status": STATUS_STANDBY,
            "reason": STANDBY_IMAGE_MISSING,
            "verified": False,
            "image_path": None,
            "detail": "Stage-2 Linux 7.3.0 kernel image path is required (--kernel-image).",
        }
    else:
        s2_check = verify_image_sha256(
            kernel_image_path,
            expected_sha256=kernel_expected_sha256,
            manifest_path=eff_s2_manifest,
        )

    preflight: Dict[str, Any] = {
        "status": STATUS_OK,
        "reason": "OK",
        "lk2nd": s1_check,
        "mainline_kernel": s2_check,
        "commands": {
            "stage1_boot": None,
            "stage1_getvar": None,
            "stage2_boot": None,
        },
    }

    if not s1_check.get("verified"):
        preflight["status"] = s1_check["status"]
        preflight["reason"] = s1_check["reason"]
        return _build_bundle(
            status=s1_check["status"],
            reason=s1_check["reason"],
            halted_stage="preflight",
            preflight=preflight,
            detail=f"Stage-1 pre-flight halted: {s1_check['detail']}",
        )

    if not s2_check.get("verified"):
        preflight["status"] = s2_check["status"]
        preflight["reason"] = s2_check["reason"]
        return _build_bundle(
            status=s2_check["status"],
            reason=s2_check["reason"],
            halted_stage="preflight",
            preflight=preflight,
            detail=f"Stage-2 pre-flight halted before stage-1 boot: {s2_check['detail']}",
        )

    # Both paths passed ancestor-symlink and SHA-256 checks; safe to resolve now.
    s1_resolved = str(Path(lk2nd_image_path).resolve())  # type: ignore[arg-type]
    s2_resolved = str(Path(kernel_image_path).resolve())  # type: ignore[arg-type]

    def _fb_cmd(*tail: str, bin_path: str = fastboot_bin) -> List[str]:
        cmd = [bin_path]
        if target_serial:
            cmd.extend(["-s", target_serial])
        cmd.extend(tail)
        return cmd

    s1_boot_argv = _fb_cmd("boot", s1_resolved)
    s1_getvar_argv = _fb_cmd("getvar", lk2nd_getvar)
    s2_boot_argv = _fb_cmd("boot", s2_resolved)
    preflight["commands"] = {
        "stage1_boot": s1_boot_argv,
        "stage1_getvar": s1_getvar_argv,
        "stage2_boot": s2_boot_argv,
    }

    for label, cmd in (
        ("stage1_boot", s1_boot_argv),
        ("stage1_getvar", s1_getvar_argv),
        ("stage2_boot", s2_boot_argv),
    ):
        ok, reason = validate_fastboot_argv(cmd)
        if not ok:
            preflight["status"] = STATUS_FAIL
            preflight["reason"] = FAIL_FORBIDDEN_COMMAND
            return _build_bundle(
                status=STATUS_FAIL,
                reason=FAIL_FORBIDDEN_COMMAND,
                halted_stage="preflight",
                preflight=preflight,
                detail=f"Forbidden fastboot command in {label}: {reason}",
            )

    completed_stages.append("preflight")

    if dry_run:
        for st_key in ("stage1_lk2nd", "stage2_mainline_linux", "stage3_lineageos_rollback"):
            stages[st_key]["reason"] = "DRY_RUN_NOT_EXECUTED"
            stages[st_key]["detail"] = "Skipped in --dry-run mode (zero subprocesses invoked)."
        return _build_bundle(
            status=STATUS_OK,
            reason="DRY_RUN_VERIFIED",
            halted_stage=None,
            preflight=preflight,
            detail=(
                "Offline SHA-256, ancestor-symlink, and RAM-only fastboot command guards "
                "passed for both stage-1 (lk2nd) and stage-2 (Linux 7.3.0) images (dry-run)."
            ),
        )

    # --- Pre-boot fastboot device check ---
    init_dev = detect_fastboot_devices(
        fastboot_bin=fastboot_bin,
        serial=target_serial,
        timeout_s=min(cmd_timeout, 10.0),
        runner=runner,
    )
    if init_dev["status"] != STATUS_OK:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": init_dev["status"],
            "reason": init_dev["reason"],
            "executed": False,
            "boot_command": s1_boot_argv,
            "devices": init_dev.get("devices", []),
            "detail": init_dev["detail"],
        }
        return _build_bundle(
            status=init_dev["status"],
            reason=init_dev["reason"],
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=init_dev["detail"],
        )

    resolved_fb = init_dev["fastboot_bin"]
    exec_fn = subprocess.run if runner is None else runner

    # --- Stage 1: Boot lk2nd, poll re-enumeration, verify lk2nd banner via getvar ---
    exec_s1_boot = _fb_cmd("boot", s1_resolved, bin_path=resolved_fb)
    ok_s1, reason_s1 = validate_fastboot_argv(exec_s1_boot)
    if not ok_s1:  # pragma: no cover - defensive guard
        raise ForbiddenFastbootCommandError(reason_s1)

    try:
        p_s1 = exec_fn(
            exec_s1_boot,
            capture_output=True,
            text=True,
            timeout=cmd_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "boot_command": exec_s1_boot,
            "detail": f"Stage-1 lk2nd fastboot boot failed: {exc}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    if p_s1.returncode != 0:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "returncode": p_s1.returncode,
            "boot_command": exec_s1_boot,
            "stdout": (p_s1.stdout or "").strip(),
            "stderr": (p_s1.stderr or "").strip(),
            "detail": f"Stage-1 lk2nd fastboot boot exited with code {p_s1.returncode}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    # Poll fastboot devices for lk2nd USB re-enumeration
    s1_deadline = now_fn() + s1_timeout
    reenum_attempts = 0
    reenum_ok = False
    last_reenum: Dict[str, Any] = {}
    while reenum_attempts < poll_cap:
        reenum_attempts += 1
        last_reenum = detect_fastboot_devices(
            fastboot_bin=fastboot_bin,
            serial=target_serial,
            timeout_s=min(cmd_timeout, 10.0),
            runner=runner,
        )
        if last_reenum["status"] == STATUS_OK:
            reenum_ok = True
            break
        if last_reenum["status"] == STATUS_FAIL:
            stages["stage1_lk2nd"] = {
                "step": "1",
                "name": "lk2nd_ram_boot_banner",
                "status": STATUS_FAIL,
                "reason": FAIL_FASTBOOT_ERROR,
                "executed": True,
                "boot_command": exec_s1_boot,
                "reenumeration_attempts": reenum_attempts,
                "detail": f"fastboot devices error during lk2nd re-enumeration: {last_reenum['detail']}",
            }
            return _build_bundle(
                status=STATUS_FAIL,
                reason=FAIL_FASTBOOT_ERROR,
                halted_stage="stage1_lk2nd",
                preflight=preflight,
                detail=stages["stage1_lk2nd"]["detail"],
            )
        remaining = s1_deadline - now_fn()
        if remaining <= 0.0:
            break
        sleep_fn(min(poll_interval, remaining))

    if not reenum_ok:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE1_REENUM_TIMEOUT,
            "executed": True,
            "boot_command": exec_s1_boot,
            "reenumeration_attempts": reenum_attempts,
            "timeout_s": s1_timeout,
            "detail": (
                f"Timed out after {s1_timeout}s waiting for lk2nd fastboot re-enumeration "
                f"({reenum_attempts} poll attempt(s))."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_STAGE1_REENUM_TIMEOUT,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    # Confirm lk2nd banner via allowlisted fastboot getvar
    exec_s1_getvar = _fb_cmd("getvar", lk2nd_getvar, bin_path=resolved_fb)
    ok_gv, reason_gv = validate_fastboot_argv(exec_s1_getvar)
    if not ok_gv:  # pragma: no cover - defensive guard
        raise ForbiddenFastbootCommandError(reason_gv)

    try:
        p_gv = exec_fn(
            exec_s1_getvar,
            capture_output=True,
            text=True,
            timeout=min(cmd_timeout, 15.0),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "boot_command": exec_s1_boot,
            "reenumeration_attempts": reenum_attempts,
            "getvar_command": exec_s1_getvar,
            "detail": f"fastboot getvar {lk2nd_getvar} failed: {exc}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    combined_gv = "\n".join(
        part for part in ((p_gv.stderr or "").strip(), (p_gv.stdout or "").strip()) if part
    ).strip()
    if p_gv.returncode != 0:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "returncode": p_gv.returncode,
            "boot_command": exec_s1_boot,
            "reenumeration_attempts": reenum_attempts,
            "getvar_command": exec_s1_getvar,
            "banner": combined_gv,
            "lk2nd_confirmed": False,
            "detail": f"fastboot getvar {lk2nd_getvar} exited with code {p_gv.returncode}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    lk2nd_confirmed = "lk2nd" in combined_gv.lower()
    if not lk2nd_confirmed:
        stages["stage1_lk2nd"] = {
            "step": "1",
            "name": "lk2nd_ram_boot_banner",
            "status": STATUS_FAIL,
            "reason": FAIL_LK2ND_BANNER_MISSING,
            "executed": True,
            "boot_command": exec_s1_boot,
            "reenumeration_attempts": reenum_attempts,
            "getvar_command": exec_s1_getvar,
            "banner": combined_gv,
            "lk2nd_confirmed": False,
            "detail": (
                f"fastboot getvar {lk2nd_getvar} succeeded but did not report an lk2nd banner."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_LK2ND_BANNER_MISSING,
            halted_stage="stage1_lk2nd",
            preflight=preflight,
            detail=stages["stage1_lk2nd"]["detail"],
        )

    stages["stage1_lk2nd"] = {
        "step": "1",
        "name": "lk2nd_ram_boot_banner",
        "status": STATUS_OK,
        "reason": "OK",
        "executed": True,
        "boot_command": exec_s1_boot,
        "reenumeration_attempts": reenum_attempts,
        "getvar_command": exec_s1_getvar,
        "banner": combined_gv,
        "lk2nd_confirmed": True,
        "detail": "Stage-1 lk2nd RAM boot and fastboot getvar banner verified.",
    }
    completed_stages.append("stage1_lk2nd")

    # --- Stage 2: Boot Linux 7.3.0, capture uname -r and bounded dmesg ---
    exec_s2_boot = _fb_cmd("boot", s2_resolved, bin_path=resolved_fb)
    ok_s2, reason_s2 = validate_fastboot_argv(exec_s2_boot)
    if not ok_s2:  # pragma: no cover - defensive guard
        raise ForbiddenFastbootCommandError(reason_s2)

    try:
        p_s2 = exec_fn(
            exec_s2_boot,
            capture_output=True,
            text=True,
            timeout=cmd_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        stages["stage2_mainline_linux"] = {
            "step": "2",
            "name": "mainline_linux_dmesg",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "boot_command": exec_s2_boot,
            "detail": f"Stage-2 Linux 7.3.0 fastboot boot failed: {exc}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage2_mainline_linux",
            preflight=preflight,
            detail=stages["stage2_mainline_linux"]["detail"],
        )

    if p_s2.returncode != 0:
        stages["stage2_mainline_linux"] = {
            "step": "2",
            "name": "mainline_linux_dmesg",
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "returncode": p_s2.returncode,
            "boot_command": exec_s2_boot,
            "stdout": (p_s2.stdout or "").strip(),
            "stderr": (p_s2.stderr or "").strip(),
            "detail": f"Stage-2 Linux 7.3.0 fastboot boot exited with code {p_s2.returncode}",
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_FASTBOOT_ERROR,
            halted_stage="stage2_mainline_linux",
            preflight=preflight,
            detail=stages["stage2_mainline_linux"]["detail"],
        )

    resolved_adb = _resolve_executable(adb_bin)
    has_serial_console = serial_console_path is not None or serial_reader is not None
    if resolved_adb is None and not has_serial_console:
        stages["stage2_mainline_linux"] = {
            "step": "2",
            "name": "mainline_linux_dmesg",
            "status": STATUS_STANDBY,
            "reason": STANDBY_ADB_MISSING,
            "executed": True,
            "transport": None,
            "boot_command": exec_s2_boot,
            "detail": (
                f"adb binary not found ({adb_bin!r}) and no --serial-console supplied; "
                "cannot capture Linux 7.3.0 logs without hardware transport."
            ),
        }
        return _build_bundle(
            status=STATUS_STANDBY,
            reason=STANDBY_ADB_MISSING,
            halted_stage="stage2_mainline_linux",
            preflight=preflight,
            detail=stages["stage2_mainline_linux"]["detail"],
        )

    s2_deadline = now_fn() + s2_timeout
    capture_attempts = 0
    s2_transport: Optional[str] = None
    uname_r = ""
    dmesg_raw = ""
    serial_chunks: List[bytes] = []
    serial_bytes_total = 0

    while capture_attempts < poll_cap:
        capture_attempts += 1
        if resolved_adb is not None:
            adb_dev = detect_adb_devices(
                adb_bin=adb_bin,
                serial=target_serial,
                timeout_s=min(cmd_timeout, 10.0),
                runner=runner,
            )
            if adb_dev["status"] == STATUS_FAIL:
                stages["stage2_mainline_linux"] = {
                    "step": "2",
                    "name": "mainline_linux_dmesg",
                    "status": STATUS_FAIL,
                    "reason": FAIL_ADB_ERROR,
                    "executed": True,
                    "transport": "adb",
                    "boot_command": exec_s2_boot,
                    "capture_attempts": capture_attempts,
                    "detail": adb_dev["detail"],
                }
                return _build_bundle(
                    status=STATUS_FAIL,
                    reason=FAIL_ADB_ERROR,
                    halted_stage="stage2_mainline_linux",
                    preflight=preflight,
                    detail=stages["stage2_mainline_linux"]["detail"],
                )
            if adb_dev["status"] == STATUS_OK:
                s2_transport = "adb"
                uname_res = _run_adb_shell_readonly(
                    resolved_adb,
                    ["uname", "-r"],
                    serial=target_serial,
                    timeout_s=min(cmd_timeout, 15.0),
                    runner=runner,
                )
                dmesg_res = _run_adb_shell_readonly(
                    resolved_adb,
                    ["dmesg"],
                    serial=target_serial,
                    timeout_s=min(cmd_timeout, 20.0),
                    runner=runner,
                )
                if not uname_res["ok"] or not dmesg_res["ok"]:
                    stages["stage2_mainline_linux"] = {
                        "step": "2",
                        "name": "mainline_linux_dmesg",
                        "status": STATUS_FAIL,
                        "reason": FAIL_STAGE2_LOG_CAPTURE_ERROR,
                        "executed": True,
                        "transport": "adb",
                        "boot_command": exec_s2_boot,
                        "capture_attempts": capture_attempts,
                        "uname_r": uname_res["stdout"].strip(),
                        "detail": (
                            f"Failed to capture uname -r ({uname_res['error']}) or "
                            f"dmesg ({dmesg_res['error']}) over adb."
                        ),
                    }
                    return _build_bundle(
                        status=STATUS_FAIL,
                        reason=FAIL_STAGE2_LOG_CAPTURE_ERROR,
                        halted_stage="stage2_mainline_linux",
                        preflight=preflight,
                        detail=stages["stage2_mainline_linux"]["detail"],
                    )
                uname_r = uname_res["stdout"].strip()
                dmesg_raw = dmesg_res["stdout"]
                break

        if has_serial_console and serial_bytes_total < dmesg_cap:
            chunk, read_err = _read_serial_console_once(
                serial_console_path or "<serial_reader>",
                max_bytes=dmesg_cap - serial_bytes_total,
                serial_reader=serial_reader,
            )
            if read_err is not None:
                stages["stage2_mainline_linux"] = {
                    "step": "2",
                    "name": "mainline_linux_dmesg",
                    "status": STATUS_FAIL,
                    "reason": FAIL_STAGE2_LOG_CAPTURE_ERROR,
                    "executed": True,
                    "transport": "serial_console",
                    "boot_command": exec_s2_boot,
                    "capture_attempts": capture_attempts,
                    "detail": f"Serial console read error: {read_err}",
                }
                return _build_bundle(
                    status=STATUS_FAIL,
                    reason=FAIL_STAGE2_LOG_CAPTURE_ERROR,
                    halted_stage="stage2_mainline_linux",
                    preflight=preflight,
                    detail=stages["stage2_mainline_linux"]["detail"],
                )
            if chunk:
                serial_chunks.append(chunk)
                serial_bytes_total += len(chunk)
                combined_serial = b"".join(serial_chunks).decode("utf-8", errors="replace")
                m_ver = _UNAME_LINUX_VERSION_RE.search(combined_serial)
                if m_ver:
                    uname_r = m_ver.group(1).strip()
                if serial_bytes_total >= dmesg_cap or (
                    uname_r
                    and all(sub in combined_serial.lower() for sub in REQUIRED_STAGE2_SUBSYSTEMS)
                ):
                    s2_transport = "serial_console"
                    dmesg_raw = combined_serial
                    break

        remaining = s2_deadline - now_fn()
        if remaining <= 0.0:
            break
        sleep_fn(min(poll_interval, remaining))

    if s2_transport is None and serial_chunks:
        s2_transport = "serial_console"
        dmesg_raw = b"".join(serial_chunks).decode("utf-8", errors="replace")
        m_ver = _UNAME_LINUX_VERSION_RE.search(dmesg_raw)
        if m_ver and not uname_r:
            uname_r = m_ver.group(1).strip()

    if s2_transport is None:
        stages["stage2_mainline_linux"] = {
            "step": "2",
            "name": "mainline_linux_dmesg",
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE2_CAPTURE_TIMEOUT,
            "executed": True,
            "transport": None,
            "boot_command": exec_s2_boot,
            "capture_attempts": capture_attempts,
            "timeout_s": s2_timeout,
            "detail": (
                f"Timed out after {s2_timeout}s waiting for read-only adb or serial console "
                f"in stage-2 Linux 7.3.0 ({capture_attempts} poll attempt(s))."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_STAGE2_CAPTURE_TIMEOUT,
            halted_stage="stage2_mainline_linux",
            preflight=preflight,
            detail=stages["stage2_mainline_linux"]["detail"],
        )

    dmesg_bounded, dmesg_bytes, dmesg_truncated = _cap_utf8_text(dmesg_raw, dmesg_cap)
    excerpt_cap = min(dmesg_cap, DEFAULT_DMESG_EXCERPT_BYTES)
    dmesg_excerpt, _, _ = _cap_utf8_text(dmesg_bounded, excerpt_cap)
    dmesg_lower = dmesg_bounded.lower()
    subsystem_checks = {sub: (sub in dmesg_lower) for sub in REQUIRED_STAGE2_SUBSYSTEMS}
    missing_subsystems = [sub for sub, found in subsystem_checks.items() if not found]
    kernel_version_ok = "7.3.0" in uname_r

    if not kernel_version_ok or missing_subsystems:
        stages["stage2_mainline_linux"] = {
            "step": "2",
            "name": "mainline_linux_dmesg",
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE2_SIGNAL_INCOMPLETE,
            "executed": True,
            "transport": s2_transport,
            "boot_command": exec_s2_boot,
            "capture_attempts": capture_attempts,
            "uname_r": uname_r,
            "kernel_version_ok": kernel_version_ok,
            "dmesg_bytes": dmesg_bytes,
            "dmesg_truncated": dmesg_truncated,
            "dmesg_excerpt": dmesg_excerpt,
            "subsystem_checks": subsystem_checks,
            "missing_subsystems": missing_subsystems,
            "detail": (
                f"Stage-2 Linux signal incomplete: uname -r={uname_r!r} "
                f"(7.3.0 ok={kernel_version_ok}), missing subsystems={missing_subsystems}."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_STAGE2_SIGNAL_INCOMPLETE,
            halted_stage="stage2_mainline_linux",
            preflight=preflight,
            detail=stages["stage2_mainline_linux"]["detail"],
        )

    stages["stage2_mainline_linux"] = {
        "step": "2",
        "name": "mainline_linux_dmesg",
        "status": STATUS_OK,
        "reason": "OK",
        "executed": True,
        "transport": s2_transport,
        "boot_command": exec_s2_boot,
        "capture_attempts": capture_attempts,
        "uname_r": uname_r,
        "kernel_version_ok": True,
        "dmesg_bytes": dmesg_bytes,
        "dmesg_truncated": dmesg_truncated,
        "dmesg_excerpt": dmesg_excerpt,
        "subsystem_checks": subsystem_checks,
        "missing_subsystems": [],
        "detail": "Stage-2 Linux 7.3.0 boot logs captured and all required subsystems observed.",
    }
    completed_stages.append("stage2_mainline_linux")

    # --- Stage 3: Wait for cold reboot into LineageOS 18.1 and verify health ---
    if resolved_adb is None:
        stages["stage3_lineageos_rollback"] = {
            "step": "3",
            "name": "cold_reboot_lineageos_recovery",
            "status": STATUS_STANDBY,
            "reason": STANDBY_ADB_MISSING,
            "executed": False,
            "detail": (
                f"adb binary not found ({adb_bin!r}); cannot verify LineageOS 18.1 rollback."
            ),
        }
        return _build_bundle(
            status=STATUS_STANDBY,
            reason=STANDBY_ADB_MISSING,
            halted_stage="stage3_lineageos_rollback",
            preflight=preflight,
            detail=stages["stage3_lineageos_rollback"]["detail"],
        )

    s3_deadline = now_fn() + s3_timeout
    s3_attempts = 0
    lineageos_version = ""
    lineageos_ready = False

    while s3_attempts < poll_cap:
        s3_attempts += 1
        adb_dev = detect_adb_devices(
            adb_bin=adb_bin,
            serial=target_serial,
            timeout_s=min(cmd_timeout, 10.0),
            runner=runner,
        )
        if adb_dev["status"] == STATUS_FAIL:
            stages["stage3_lineageos_rollback"] = {
                "step": "3",
                "name": "cold_reboot_lineageos_recovery",
                "status": STATUS_FAIL,
                "reason": FAIL_ADB_ERROR,
                "executed": True,
                "poll_attempts": s3_attempts,
                "detail": adb_dev["detail"],
            }
            return _build_bundle(
                status=STATUS_FAIL,
                reason=FAIL_ADB_ERROR,
                halted_stage="stage3_lineageos_rollback",
                preflight=preflight,
                detail=stages["stage3_lineageos_rollback"]["detail"],
            )
        if adb_dev["status"] == STATUS_OK:
            prop_res = _run_adb_shell_readonly(
                resolved_adb,
                ["getprop", "ro.lineage.version"],
                serial=target_serial,
                timeout_s=min(cmd_timeout, 10.0),
                runner=runner,
            )
            candidate_ver = prop_res["stdout"].strip() if prop_res["ok"] else ""
            if "18.1" in candidate_ver:
                lineageos_version = candidate_ver
                lineageos_ready = True
                break

        remaining = s3_deadline - now_fn()
        if remaining <= 0.0:
            break
        sleep_fn(min(poll_interval, remaining))

    if not lineageos_ready:
        stages["stage3_lineageos_rollback"] = {
            "step": "3",
            "name": "cold_reboot_lineageos_recovery",
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE3_ROLLBACK_TIMEOUT,
            "executed": True,
            "poll_attempts": s3_attempts,
            "timeout_s": s3_timeout,
            "lineageos_version": lineageos_version or None,
            "detail": (
                f"Timed out after {s3_timeout}s waiting for cold-reboot recovery to "
                f"LineageOS 18.1 via adb ({s3_attempts} poll attempt(s))."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_STAGE3_ROLLBACK_TIMEOUT,
            halted_stage="stage3_lineageos_rollback",
            preflight=preflight,
            detail=stages["stage3_lineageos_rollback"]["detail"],
        )

    wd_res = _run_adb_shell_readonly(
        resolved_adb,
        ["pgrep", "-f", "deck_watchdog.sh"],
        serial=target_serial,
        timeout_s=min(cmd_timeout, 10.0),
        runner=runner,
    )
    diag_res = _run_adb_shell_readonly(
        resolved_adb,
        ["ls", "-l", "/dev/diag"],
        serial=target_serial,
        timeout_s=min(cmd_timeout, 10.0),
        runner=runner,
    )
    port_res = _run_adb_shell_readonly(
        resolved_adb,
        ["ss", "-ltn"],
        serial=target_serial,
        timeout_s=min(cmd_timeout, 10.0),
        runner=runner,
    )
    if not port_res["ok"]:
        port_res = _run_adb_shell_readonly(
            resolved_adb,
            ["netstat", "-ltn"],
            serial=target_serial,
            timeout_s=min(cmd_timeout, 10.0),
            runner=runner,
        )

    checks = {
        "lineageos_18_1": True,
        "deck_watchdog_sh": bool(wd_res["ok"] and wd_res["stdout"].strip()),
        "dev_diag": bool(diag_res["ok"] and "/dev/diag" in diag_res["stdout"]),
        "port_8400": bool(port_res["ok"] and _PORT_8400_RE.search(port_res["stdout"]) is not None),
    }
    failed_checks = [name for name, passed in checks.items() if not passed]

    if failed_checks:
        stages["stage3_lineageos_rollback"] = {
            "step": "3",
            "name": "cold_reboot_lineageos_recovery",
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE3_ROLLBACK_UNHEALTHY,
            "executed": True,
            "poll_attempts": s3_attempts,
            "lineageos_version": lineageos_version,
            "checks": checks,
            "failed_checks": failed_checks,
            "detail": (
                f"LineageOS 18.1 recovered ({lineageos_version}), but health checks failed: "
                f"{failed_checks}."
            ),
        }
        return _build_bundle(
            status=STATUS_FAIL,
            reason=FAIL_STAGE3_ROLLBACK_UNHEALTHY,
            halted_stage="stage3_lineageos_rollback",
            preflight=preflight,
            detail=stages["stage3_lineageos_rollback"]["detail"],
        )

    stages["stage3_lineageos_rollback"] = {
        "step": "3",
        "name": "cold_reboot_lineageos_recovery",
        "status": STATUS_OK,
        "reason": "OK",
        "executed": True,
        "poll_attempts": s3_attempts,
        "lineageos_version": lineageos_version,
        "checks": checks,
        "failed_checks": [],
        "detail": (
            "Cold-reboot recovery to LineageOS 18.1 verified with deck_watchdog.sh, "
            "/dev/diag, and :8400 healthy."
        ),
    }
    completed_stages.append("stage3_lineageos_rollback")

    return _build_bundle(
        status=STATUS_OK,
        reason="MAINLINE_VERIFICATION_PASSED",
        halted_stage=None,
        preflight=preflight,
        detail=(
            "Completed Steps 1-3: lk2nd RAM boot banner, Linux 7.3.0 dmesg capture, "
            "and LineageOS 18.1 cold-reboot recovery verified."
        ),
    )

