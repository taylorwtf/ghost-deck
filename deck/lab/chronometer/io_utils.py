"""Stdlib-only I/O, locking, atomic JSON, bounded copy-truncate JSONL, and RSS utilities."""

from __future__ import annotations

import calendar
import errno
import fcntl
import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from . import (
    DEFAULT_JSONL_MAX_BACKUPS,
    DEFAULT_JSONL_MAX_BYTES,
    ENV_APPLY,
    ENV_OPT_IN,
)


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def parse_utc_iso(value: Optional[str]) -> Optional[float]:
    """Parse an ISO-8601 UTC timestamp string (``YYYY-MM-DDTHH:MM:SS[.fff]Z``) to POSIX epoch."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        # Handle leap second (:60) gracefully by clamping to :59 + 1.0s
        if "T" in text and ":60" in text:
            try:
                fixed = text.replace(":60", ":59", 1)
                dt = datetime.fromisoformat(fixed)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp() + 1.0
            except ValueError:
                return None
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def rtc_tuple_to_epoch(
    year: int, month: int, day: int, hour: int, minute: int, sec: int
) -> Optional[float]:
    """Convert UTC calendar fields from ``struct rtc_time`` to POSIX epoch seconds."""
    if not (1970 <= year <= 2199 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= sec <= 60):
        return None
    try:
        return float(calendar.timegm((year, month, day, hour, minute, min(sec, 59), 0, 0, 0))) + (
            1.0 if sec == 60 else 0.0
        )
    except (OverflowError, ValueError):
        return None


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_CHRONOMETER=1`` is explicitly set."""
    source = os.environ if env is None else env
    return str(source.get(ENV_OPT_IN, "")).strip() == "1"


def is_apply_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_CHRONOMETER_APPLY=1`` is explicitly set."""
    source = os.environ if env is None else env
    return str(source.get(ENV_APPLY, "")).strip() == "1"


def acquire_exclusive_lock(lockfile_path: Union[str, Path]) -> Optional[int]:
    """Acquire a non-blocking exclusive ``flock`` on ``lockfile_path``.

    Refuses symlinks via ``O_NOFOLLOW``. Returns open fd on success, or ``None``
    on contention or unsafe path.
    """
    path_str = str(lockfile_path)
    parent = os.path.dirname(os.path.abspath(path_str))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.islink(path_str):
        return None
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path_str, flags, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return fd


def release_exclusive_lock(fd: Optional[int]) -> None:
    """Release and close an exclusive lock file descriptor."""
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def write_json_atomic(path: Union[str, Path], payload: Dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` using a PID-scoped temp file + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise


def copy_truncate_rotate(
    path: Union[str, Path],
    max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    max_backups: int = DEFAULT_JSONL_MAX_BACKUPS,
) -> bool:
    """Copy-truncate ``path`` when its size reaches ``max_bytes``.

    Preserves the file inode so active tail readers do not break, while bounding
    total on-disk telemetry size.
    """
    path_str = str(path)
    if max_bytes <= 0:
        return False
    try:
        st = os.lstat(path_str)
    except OSError:
        return False
    if os.path.islink(path_str) or st.st_size < max_bytes:
        return False

    if max_backups > 0:
        oldest = f"{path_str}.{max_backups}"
        if os.path.lexists(oldest):
            try:
                os.unlink(oldest)
            except OSError:
                pass
        for idx in range(max_backups - 1, 0, -1):
            src = f"{path_str}.{idx}"
            dst = f"{path_str}.{idx + 1}"
            if os.path.isfile(src) and not os.path.islink(src):
                if os.path.lexists(dst):
                    try:
                        os.unlink(dst)
                    except OSError:
                        pass
                os.replace(src, dst)
        first = f"{path_str}.1"
        if os.path.lexists(first):
            try:
                os.unlink(first)
            except OSError:
                pass
        shutil.copyfile(path_str, first)
        try:
            os.chmod(first, 0o644)
        except OSError:
            pass

    os.truncate(path_str, 0)
    return True


def append_jsonl_bounded(
    path: Union[str, Path],
    record: Dict[str, Any],
    max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    max_backups: int = DEFAULT_JSONL_MAX_BACKUPS,
) -> bool:
    """Append a JSONL record after enforcing copy-truncate rotation.

    Returns True if a copy-truncate rotation occurred before appending.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rotated = copy_truncate_rotate(target, max_bytes=max_bytes, max_backups=max_backups)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
    return rotated


def errno_name(code: Optional[int]) -> Optional[str]:
    """Convert an integer ``errno`` to its symbolic name (e.g. ``EPERM``)."""
    if code is None or code == 0:
        return None
    return errno.errorcode.get(code, f"ERRNO_{code}")


def measure_self_rss_mb(proc_root: str = "/proc") -> Optional[float]:
    """Return current process VmRSS in MiB, or None if unreadable."""
    status_path = Path(proc_root) / str(os.getpid()) / "status"
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024.0, 2)
    return None
