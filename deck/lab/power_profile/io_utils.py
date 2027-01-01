"""Shared I/O, flock single-writer safety, and sysfs inspection utilities.

Strictly Python 3 standard library only, offline-first, and self-healing.
"""

from __future__ import annotations

import errno
import math
import os
import stat
import sys
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import (
    DEFAULT_LOCK_DIR,
    DOMAIN_LOCK_FILENAMES,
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
        STANDBY_LOCK_CONTENDED,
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
        STANDBY_LOCK_CONTENDED,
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

    def __init__(
        self,
        lock_path: str,
        *,
        owner_pid: Optional[int] = None,
        reason: str = STANDBY_LOCK_CONTENDED,
        message: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> None:
        self.domain = domain
        super().__init__(
            lock_path,
            owner_pid=owner_pid,
            reason=reason,
            message=message,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload = super().to_dict()
        payload["lock_domain"] = self.domain
        return payload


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


class DomainLockSet:
    """Deadlock-free multi-domain flock manager backed by ``SingleInstanceLock``.

    Maps named sysfs domains (``pmic``, ``cpufreq``, ``devfreq``) to individual
    lockfiles under ``lock_dir`` (defaulting to ``DEFAULT_LOCK_DIR``). Multiple
    domains are acquired in deterministic alphabetical order and released in
    reverse order. If any domain fails to acquire, all previously acquired locks
    are immediately released in reverse order before raising ``LockBusyError``.
    """

    def __init__(
        self,
        domains: Iterable[str],
        *,
        lock_dir: Optional[str] = None,
        registry: Optional[Mapping[str, str]] = None,
    ) -> None:
        if isinstance(domains, (str, bytes)):
            raise TypeError(
                "domains must be an iterable of domain names, not a bare string"
            )
        reg = DOMAIN_LOCK_FILENAMES if registry is None else registry
        raw_domains = list(domains)
        if not raw_domains:
            raise ValueError("At least one lock domain must be specified")
        unknown = sorted({d for d in raw_domains if d not in reg})
        if unknown:
            raise ValueError(
                f"Unknown lock domain(s): {unknown!r}; "
                f"expected subset of {tuple(sorted(reg))}"
            )

        self.lock_dir = lock_dir if lock_dir is not None else DEFAULT_LOCK_DIR
        self.domains: Tuple[str, ...] = tuple(sorted(set(raw_domains)))
        self.lock_paths: Dict[str, str] = {
            domain: os.path.join(self.lock_dir, reg[domain])
            for domain in self.domains
        }
        self._acquired: List[Tuple[str, SingleInstanceLock]] = []

    @property
    def locked(self) -> bool:
        return len(self._acquired) == len(self.domains) and all(
            lock.locked for _, lock in self._acquired
        )

    @property
    def held_domains(self) -> Tuple[str, ...]:
        return tuple(domain for domain, lock in self._acquired if lock.locked)

    def acquire(self) -> None:
        """Acquire all configured domain locks in alphabetical order (idempotent)."""
        if self.locked:
            return
        for domain in self.domains:
            lock_path = self.lock_paths[domain]
            lock = SingleInstanceLock(lock_path)
            try:
                lock.acquire()
            except LockBusyError as exc:
                self.release()
                if exc.reason == STANDBY_LOCK_UNSAFE_SYMLINK:
                    msg = (
                        f"Unsafe symlink lockfile rejected for domain '{domain}': "
                        f"{exc.lock_path}"
                    )
                else:
                    pid_suffix = (
                        f" (owner_pid={exc.owner_pid})"
                        if exc.owner_pid is not None
                        else ""
                    )
                    msg = (
                        f"Lock already held for domain '{domain}': "
                        f"{exc.lock_path}{pid_suffix}"
                    )
                raise LockBusyError(
                    exc.lock_path,
                    owner_pid=exc.owner_pid,
                    reason=exc.reason,
                    domain=domain,
                    message=msg,
                ) from exc
            except BaseException:
                self.release()
                raise
            self._acquired.append((domain, lock))

    def release(self) -> None:
        """Release all acquired domain locks in reverse acquisition order (idempotent)."""
        acquired = self._acquired
        self._acquired = []
        for _, lock in reversed(acquired):
            lock.release()

    def __enter__(self) -> "DomainLockSet":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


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


def safe_read_text(path: str) -> Optional[str]:
    """Read a sysfs or procfs file safely, returning None on any OSError."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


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
    """Detect whether /sys (or required sysfs subpaths) is mounted and populated.

    Checks directory existence, expected sysfs top-level subdirectories
    (``devices``, ``class``, ``block``), and ``<proc_root>/mounts`` when
    inspecting ``/sys`` (or when ``<proc_root>/mounts`` is explicitly provided
    alongside a custom ``proc_root``). Accepts both a full ``sysfs`` mount at
    ``norm_sys`` and restricted ``sysfs`` subpath bind-mounts under
    ``norm_sys + "/"``, recording all matched mount paths so callers can
    distinguish full mounts from partial subpath mounts.
    """
    norm_sys = os.path.normpath(sys_root)
    result: Dict[str, Any] = {
        "sys_root": norm_sys,
        "available": False,
        "exists": False,
        "populated": False,
        "proc_mounts_checked": False,
        "proc_mounts_sysfs": None,
        "full_mount": False,
        "sysfs_mounts": [],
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
    # cross-check /proc/mounts to verify at least one sysfs mount at norm_sys
    # or under norm_sys + "/".
    mounts_path = os.path.join(proc_root, "mounts")
    should_check_mounts = norm_sys == "/sys" or (
        os.path.normpath(proc_root) != "/proc" and os.path.isfile(mounts_path)
    )
    if should_check_mounts and os.path.isfile(mounts_path):
        mounts_text = safe_read_text(mounts_path)
        if mounts_text is not None:
            result["proc_mounts_checked"] = True
            full_mount = False
            subpath_prefix = "/" if norm_sys == "/" else norm_sys.rstrip("/") + "/"
            sysfs_mounts = []
            partial_mounts = []
            seen = set()
            for line in mounts_text.splitlines():
                parts = line.split()
                if len(parts) < 3 or parts[2] != "sysfs":
                    continue
                mount_point = parts[1]
                if mount_point == norm_sys:
                    full_mount = True
                    if mount_point not in seen:
                        seen.add(mount_point)
                        sysfs_mounts.append(mount_point)
                elif mount_point.startswith(subpath_prefix):
                    if mount_point not in seen:
                        seen.add(mount_point)
                        sysfs_mounts.append(mount_point)
                        partial_mounts.append(mount_point)
            mounted = full_mount or bool(partial_mounts)
            result["proc_mounts_sysfs"] = mounted
            result["full_mount"] = full_mount
            result["sysfs_mounts"] = sysfs_mounts
            result["partial_mounts"] = partial_mounts
            if not mounted:
                result["reason"] = "sysfs_not_in_proc_mounts"
                return result
            if not full_mount:
                result["diagnostic"] = (
                    f"Subpath sysfs bind-mount(s) detected under {norm_sys}: "
                    f"{', '.join(partial_mounts)}"
                )

    result["available"] = True
    result["reason"] = "ok"
    return result


def inspect_sysfs_node(
    path: str,
    *,
    read_value: bool = True,
    access_fn: Callable[[str, int], bool] = os.access,
    sysfs_available: bool = True,
) -> Dict[str, Any]:
    """Read-only inspection of a single sysfs node's existence, mode bits, and write eligibility.

    Never writes to the filesystem.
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
        st = os.stat(path)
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
    has_write_bit = bool(mode_bits & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    readable = bool(access_fn(path, os.R_OK))
    writable = bool(access_fn(path, os.W_OK))
    # Require both mode write bit and os.access(W_OK) so root checks don't
    # misclassify 0444 read-only sysfs nodes as writable.
    write_eligible = has_write_bit and writable

    value: Optional[str] = None
    read_error: Optional[str] = None
    if read_value and readable:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                value = handle.read().strip()
        except OSError as exc:
            read_error = f"{type(exc).__name__}: {exc}"

    verification_status = VERIFY_WRITABLE if write_eligible else VERIFY_READONLY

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
    "DomainLockSet",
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
