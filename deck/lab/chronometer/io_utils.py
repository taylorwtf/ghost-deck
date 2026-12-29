"""Stdlib-only I/O, locking, atomic JSON, bounded copy-truncate JSONL, and RSS utilities."""

from __future__ import annotations

import calendar
import errno
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from . import (
    DEFAULT_JSONL_MAX_BACKUPS,
    DEFAULT_JSONL_MAX_BYTES,
    ENV_APPLY,
    ENV_OPT_IN,
)

try:
    from deck.lab.runtime import (
        acquire_exclusive_lock,
        append_regular_bytes as _runtime_append_regular_bytes,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        measure_self_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        acquire_exclusive_lock,
        append_regular_bytes as _runtime_append_regular_bytes,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        measure_self_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )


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
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


def is_apply_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_CHRONOMETER_APPLY=1`` is explicitly set."""
    return _runtime_is_opt_in_enabled(ENV_APPLY, env=env)


def write_json_atomic(path: Union[str, Path], payload: Dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` via sibling temp file + ``os.fsync`` + ``os.replace``."""
    _runtime_write_json_atomic(path, payload, mode=0o644)


def copy_truncate_rotate(
    path: Union[str, Path],
    max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    max_backups: int = DEFAULT_JSONL_MAX_BACKUPS,
) -> bool:
    """Copy-truncate ``path`` when its size reaches ``max_bytes``.

    Preserves the file inode so active tail readers do not break, while bounding
    total on-disk telemetry size.
    """
    path_str = os.fspath(path)
    if max_bytes <= 0:
        return False
    if os.path.islink(path_str):
        return False
    try:
        st = os.lstat(path_str)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
        return False

    open_flags = (
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path_str, open_flags)
    except OSError:
        return False

    try:
        fd_st = os.fstat(fd)
        if not stat.S_ISREG(fd_st.st_mode) or fd_st.st_size < max_bytes:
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
                try:
                    src_st = os.lstat(src)
                except OSError:
                    continue
                if stat.S_ISREG(src_st.st_mode):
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
            dst_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_TRUNC
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            try:
                dst_fd = os.open(first, dst_flags, 0o644)
            except OSError as exc:
                if exc.errno in (errno.EISDIR, errno.ENXIO):
                    raise OSError(errno.EINVAL, "not a regular file", first) from exc
                raise
            dst_owned = True
            try:
                dst_st = os.fstat(dst_fd)
                if not stat.S_ISREG(dst_st.st_mode):
                    raise OSError(errno.EINVAL, "not a regular file", first)
                os.lseek(fd, 0, os.SEEK_SET)
                dst_fh = os.fdopen(dst_fd, "wb")
                dst_owned = False
                with dst_fh:
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                    dst_fh.flush()
            except BaseException:
                if dst_owned:
                    try:
                        os.close(dst_fd)
                    except OSError:
                        pass
                raise
            try:
                os.chmod(first, 0o644)
            except OSError:
                pass

        os.ftruncate(fd, 0)
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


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
    target_str = os.fspath(target)
    if os.path.islink(target_str):
        raise OSError(errno.ELOOP, "refusing symlink target", target_str)
    try:
        st = os.lstat(target_str)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "refusing symlink target", target_str)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", target_str)

    target.parent.mkdir(parents=True, exist_ok=True)
    rotated = copy_truncate_rotate(target, max_bytes=max_bytes, max_backups=max_backups)
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    _runtime_append_regular_bytes(target_str, line, create_parent=False)
    return rotated


def errno_name(code: Optional[int]) -> Optional[str]:
    """Convert an integer ``errno`` to its symbolic name (e.g. ``EPERM``)."""
    if code is None or code == 0:
        return None
    return errno.errorcode.get(code, f"ERRNO_{code}")


__all__ = [
    "acquire_exclusive_lock",
    "append_jsonl_bounded",
    "copy_truncate_rotate",
    "errno_name",
    "is_apply_enabled",
    "is_opt_in_enabled",
    "measure_self_rss_mb",
    "parse_utc_iso",
    "release_exclusive_lock",
    "rtc_tuple_to_epoch",
    "utc_iso",
    "write_json_atomic",
]
