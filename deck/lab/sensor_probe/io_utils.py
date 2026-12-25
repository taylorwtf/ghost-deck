"""Atomic JSON state snapshots, rotating JSONL logging, and flock single-instance guards."""
from __future__ import annotations

import os
import sys
from typing import Any, Optional

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_UNSAFE_SYMLINK,
        append_jsonl as _runtime_append_jsonl,
        is_lock_held,
        lock_io_error_from_result,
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
        is_lock_held,
        lock_io_error_from_result,
        write_json_atomic as _runtime_write_json_atomic,
    )


class LockBusyError(LockContentionError):
    """Raised when another instance already holds the flock lock."""


class SingleInstanceLock(LabInstanceLock):
    """Non-blocking flock-based single-instance guard."""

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


def atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON to path via sibling temp file + fsync + os.replace."""
    _runtime_write_json_atomic(path, payload, prefix=".tmp_sensor_state_")


def append_jsonl(
    path: str,
    record: dict[str, Any],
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


__all__ = [
    "DEFAULT_JSONL_BACKUPS",
    "DEFAULT_MAX_JSONL_BYTES",
    "LabInstanceLock",
    "LockBusyError",
    "LockContentionError",
    "RotatingJsonlWriter",
    "SingleInstanceLock",
    "append_jsonl",
    "atomic_write_json",
    "is_lock_held",
]
