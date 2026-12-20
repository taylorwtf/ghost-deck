"""Atomic JSON state snapshots, rotating JSONL logging, and flock single-instance guards."""
from __future__ import annotations

import errno
import fcntl
import os
import stat
import sys
from typing import Any, IO, Optional

try:
    from deck import safe_io
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    import safe_io

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        is_lock_held,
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
        is_lock_held,
    )


class LockBusyError(LockContentionError):
    """Raised when another instance already holds the flock lock."""


class SingleInstanceLock(LabInstanceLock):
    """Non-blocking flock-based single-instance guard."""

    def __init__(self, lock_path: str) -> None:
        super().__init__(lock_path)
        self._fh: Optional[IO[str]] = None

    def acquire(self) -> None:  # type: ignore[override]
        fh = safe_io.open_nofollow_lock(
            self.lock_path,
            mode=0o600,
            create_parent=True,
            blocking=False,
            pid_text=f"{os.getpid()}\n",
        )
        if fh is None:
            raise LockBusyError(
                self.lock_path,
                message=f"Lock already held: {self.lock_path}",
            )
        self._fh = fh
        self._fd = fh.fileno()

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            super().release()
            return
        self._fh = None
        self._fd = None
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def is_lock_held(lock_path: str) -> bool:
    """Return True if another process currently holds an flock on lock_path."""
    if not os.path.lexists(lock_path):
        return False
    fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Refusing non-regular lockfile", lock_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON to path via a sibling temp file + fsync + os.replace."""
    safe_io.atomic_write_json_safe(
        path,
        payload,
        indent=2,
        sort_keys=True,
        trailing_newline=True,
        prefix=".tmp_sensor_state_",
        suffix=".json",
        create_parent=True,
    )


def append_jsonl(
    path: str,
    record: dict[str, Any],
    *,
    max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
    backup_count: int = DEFAULT_JSONL_BACKUPS,
    writer: Optional[RotatingJsonlWriter] = None,
) -> None:
    """Append a single compact JSON record through the size-capped rotating writer."""
    target_writer = writer or RotatingJsonlWriter(
        path,
        max_total_bytes=max_total_bytes,
        backup_count=backup_count,
    )
    target_writer.append(record)
