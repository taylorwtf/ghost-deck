"""Shared I/O, flock single-writer safety, and sysfs inspection utilities.

Strictly Python 3 standard library only, offline-first, and self-healing.
"""

from __future__ import annotations

import errno
import math
import os
import stat
import sys
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from . import (
    ENV_OPT_IN,
    VERIFY_MISSING,
    VERIFY_READONLY,
    VERIFY_UNVERIFIED,
    VERIFY_WRITABLE,
)

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_UNSAFE_SYMLINK,
        append_jsonl as _runtime_append_jsonl,
        atomic_write_text as _runtime_atomic_write_text,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lock_io_error_from_result,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_UNSAFE_SYMLINK,
        append_jsonl as _runtime_append_jsonl,
        atomic_write_text as _runtime_atomic_write_text,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lock_io_error_from_result,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when DECK_LAB_POWER_PROFILE=1 is explicitly set."""
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


class LockBusyError(LockContentionError):
    """Raised when another writer already holds the non-blocking flock or lockfile is unsafe."""


class SingleInstanceLock(LabInstanceLock):
    """Non-blocking flock-based single-writer lockfile delegating to ``LabInstanceLock``."""

    def acquire(self) -> None:  # type: ignore[override]
        res = self.try_acquire()
        if not res.acquired:
            io_err = lock_io_error_from_result(res)
            if io_err is not None:
                raise io_err
            raise LockBusyError(
                res.lock_path,
                owner_pid=res.owner_pid,
                reason=res.reason,
                message=(
                    f"Unsafe symlink lockfile rejected: {res.lock_path}"
                    if res.reason == STANDBY_LOCK_UNSAFE_SYMLINK
                    else f"Lock already held: {res.lock_path}"
                ),
            )


def atomic_write_text(path: str, content: str) -> None:
    """Atomically write UTF-8 text to path via sibling temp file + fsync + replace."""
    _runtime_atomic_write_text(path, content, prefix=".tmp_power_profile_")


def atomic_write_json(path: str, payload: Mapping[str, Any]) -> None:
    """Atomically write formatted JSON to path."""
    _runtime_write_json_atomic(path, payload, prefix=".tmp_power_profile_")


def append_jsonl(
    path: str,
    record: Mapping[str, Any],
    *,
    max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
    backup_count: int = DEFAULT_JSONL_BACKUPS,
    writer: Optional[RotatingJsonlWriter] = None,
) -> None:
    """Append a single compact JSON record through the size-capped rotating writer."""
    _runtime_append_jsonl(
        path,
        record,
        max_total_bytes=max_total_bytes,
        backup_count=backup_count,
        writer=writer,
    )


DEFAULT_MAX_READ_BYTES = 65536


def _read_fd_capped(fd: int, max_bytes: int) -> str:
    """Read at most ``max_bytes`` bytes from an open file descriptor and decode UTF-8."""
    chunks = []
    remaining = max(0, int(max_bytes))
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 8192))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def safe_read_text(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_READ_BYTES,
) -> Optional[str]:
    """Read a regular sysfs or procfs file safely without blocking, returning None on error.

    Follows symlinks (e.g. ``/proc/mounts -> self/mounts``) while opening with
    ``O_NONBLOCK``, verifying ``stat.S_ISREG`` on the opened descriptor, and
    capping the read size to ``max_bytes``.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd: Optional[int] = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        return _read_fd_capped(fd, max_bytes)
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def safe_write_text(path: str, value: str) -> Tuple[bool, Optional[str]]:
    """Write a value to an existing regular sysfs attribute without following leaf symlinks."""
    if os.path.islink(path):
        return False, f"OSError: Refusing to write through symlink: {path}"
    flags = os.O_WRONLY | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd: Optional[int] = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, f"OSError: Refusing to write non-regular file: {path}"
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with handle:
            handle.write(str(value))
        return True, None
    except (OSError, PermissionError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def check_sysfs_available(
    sys_root: str = "/sys",
    proc_root: str = "/proc",
) -> Dict[str, Any]:
    """Detect whether /sys is mounted and populated (handles Ubuntu chroot missing /sys).

    Checks directory existence, expected sysfs top-level subdirectories
    (``devices``, ``class``, ``block``), and ``<proc_root>/mounts`` when
    inspecting ``/sys`` (or when ``<proc_root>/mounts`` is explicitly provided
    alongside a custom ``proc_root``).
    """
    norm_sys = os.path.normpath(sys_root)
    result: Dict[str, Any] = {
        "sys_root": norm_sys,
        "available": False,
        "exists": False,
        "populated": False,
        "proc_mounts_checked": False,
        "proc_mounts_sysfs": None,
        "partial_mounts": [],
        "reason": None,
        "diagnostic": None,
    }

    if not os.path.isdir(norm_sys):
        result["reason"] = "sys_root_missing"
        return result
    result["exists"] = True

    try:
        entries = set(os.listdir(norm_sys))
    except OSError as exc:
        result["reason"] = f"sys_root_unreadable: {exc}"
        return result

    expected = {"devices", "class", "block"}
    populated = bool(entries.intersection(expected))
    result["populated"] = populated
    if not populated:
        result["reason"] = "sysfs_unmounted_or_empty"
        return result

    # When inspecting real /sys (or when a custom proc_root/mounts is supplied),
    # cross-check /proc/mounts to catch unmounted chroot directories or partial
    # subpath fallback mounts (e.g. battery-only bind-mounts).
    mounts_path = os.path.join(proc_root, "mounts")
    should_check_mounts = norm_sys == "/sys" or (
        os.path.normpath(proc_root) != "/proc" and os.path.isfile(mounts_path)
    )
    if should_check_mounts and os.path.isfile(mounts_path):
        mounts_text = safe_read_text(mounts_path)
        if mounts_text is not None:
            result["proc_mounts_checked"] = True
            mounted = False
            subpath_prefix = norm_sys.rstrip("/") + "/"
            partial_mounts = []
            for line in mounts_text.splitlines():
                parts = line.split()
                if len(parts) < 3 or parts[2] != "sysfs":
                    continue
                if parts[1] == norm_sys:
                    mounted = True
                    break
                if parts[1].startswith(subpath_prefix):
                    partial_mounts.append(parts[1])
            result["proc_mounts_sysfs"] = mounted
            if not mounted:
                if partial_mounts:
                    result["partial_mounts"] = partial_mounts
                    result["reason"] = "sysfs_partial_mount_only"
                    result["diagnostic"] = (
                        f"Full sysfs is not mounted at {norm_sys}; only partial "
                        f"fallback sysfs subpath mount(s) detected: "
                        f"{', '.join(partial_mounts)}"
                    )
                else:
                    result["reason"] = "sysfs_not_in_proc_mounts"
                return result

    result["available"] = True
    result["reason"] = "ok"
    return result


def inspect_sysfs_node(
    path: str,
    *,
    read_value: bool = True,
    access_fn: Callable[[str, int], bool] = os.access,
    sysfs_available: bool = True,
    max_bytes: int = DEFAULT_MAX_READ_BYTES,
) -> Dict[str, Any]:
    """Read-only inspection of a single sysfs node's existence, mode bits, and write eligibility.

    Never writes to the filesystem. Rejects leaf symlinks and non-regular files
    while preserving parent directory symlink traversal (e.g. ``/sys/class/*``
    and ``cpu0/cpufreq``).
    """
    if not sysfs_available:
        return {
            "path": path,
            "exists": False,
            "mode_octal": None,
            "owner_uid": None,
            "owner_gid": None,
            "readable": False,
            "writable": False,
            "has_write_mode_bit": False,
            "write_eligible": False,
            "value": None,
            "verification_status": VERIFY_UNVERIFIED,
            "error": "sysfs_unavailable",
        }

    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return {
                "path": path,
                "exists": False,
                "mode_octal": None,
                "owner_uid": None,
                "owner_gid": None,
                "readable": False,
                "writable": False,
                "has_write_mode_bit": False,
                "write_eligible": False,
                "value": None,
                "verification_status": VERIFY_MISSING,
                "error": None,
            }
        return {
            "path": path,
            "exists": False,
            "mode_octal": None,
            "owner_uid": None,
            "owner_gid": None,
            "readable": False,
            "writable": False,
            "has_write_mode_bit": False,
            "write_eligible": False,
            "value": None,
            "verification_status": VERIFY_UNVERIFIED,
            "error": f"{type(exc).__name__}: {exc}",
        }

    mode_bits = stat.S_IMODE(st.st_mode)
    if stat.S_ISLNK(st.st_mode):
        return {
            "path": path,
            "exists": True,
            "mode_octal": f"0o{mode_bits:03o}",
            "owner_uid": st.st_uid,
            "owner_gid": st.st_gid,
            "readable": False,
            "writable": False,
            "has_write_mode_bit": False,
            "write_eligible": False,
            "value": None,
            "verification_status": VERIFY_UNVERIFIED,
            "error": f"OSError: Refusing to inspect symlink: {path}",
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "path": path,
            "exists": True,
            "mode_octal": f"0o{mode_bits:03o}",
            "owner_uid": st.st_uid,
            "owner_gid": st.st_gid,
            "readable": False,
            "writable": False,
            "has_write_mode_bit": False,
            "write_eligible": False,
            "value": None,
            "verification_status": VERIFY_UNVERIFIED,
            "error": f"OSError: Refusing to inspect non-regular file: {path}",
        }

    has_write_bit = bool(mode_bits & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    readable = bool(access_fn(path, os.R_OK))
    writable = bool(access_fn(path, os.W_OK))
    # Require both mode write bit and os.access(W_OK) so root checks don't
    # misclassify 0444 read-only sysfs nodes as writable.
    write_eligible = has_write_bit and writable
    verification_status = VERIFY_WRITABLE if write_eligible else VERIFY_READONLY

    value: Optional[str] = None
    read_error: Optional[str] = None
    if read_value and readable:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        fd: Optional[int] = None
        try:
            fd = os.open(path, flags)
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                readable = False
                writable = False
                has_write_bit = False
                write_eligible = False
                verification_status = VERIFY_UNVERIFIED
                read_error = f"OSError: Refusing to inspect non-regular file: {path}"
            else:
                value = _read_fd_capped(fd, max_bytes)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                readable = False
                writable = False
                has_write_bit = False
                write_eligible = False
                verification_status = VERIFY_UNVERIFIED
            read_error = f"{type(exc).__name__}: {exc}"
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    return {
        "path": path,
        "exists": True,
        "mode_octal": f"0o{mode_bits:03o}",
        "owner_uid": st.st_uid,
        "owner_gid": st.st_gid,
        "readable": readable,
        "writable": writable,
        "has_write_mode_bit": has_write_bit,
        "write_eligible": write_eligible,
        "value": value,
        "verification_status": verification_status,
        "error": read_error,
    }


def validate_finite_seconds(
    value: float,
    name: str,
    *,
    strictly_positive: bool = False,
) -> float:
    """Convert ``value`` to float and verify it is finite (and optionally > 0)."""
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ValueError(f"{name} must be a finite number")
    if strictly_positive and seconds <= 0:
        raise ValueError(f"{name} must be strictly positive (> 0)")
    return seconds


__all__ = [
    "LockBusyError",
    "SingleInstanceLock",
    "append_jsonl",
    "atomic_write_json",
    "atomic_write_text",
    "check_sysfs_available",
    "inspect_sysfs_node",
    "is_opt_in_enabled",
    "safe_read_text",
    "safe_write_text",
    "utc_iso",
    "validate_finite_seconds",
]
