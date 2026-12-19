"""Atomic JSON state snapshots, JSONL logging, and flock single-instance guards."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import sys
from typing import Any, IO, Optional

try:
    from deck import safe_io
except ImportError:
    _deck_dir = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    import safe_io


class LockBusyError(RuntimeError):
    """Raised when another instance already holds the flock lock."""


class SingleInstanceLock:
    """Non-blocking flock-based single-instance guard."""

    def __init__(self, lock_path: str) -> None:
        self.lock_path = lock_path
        self._fd: Optional[int] = None
        self._fh: Optional[IO[str]] = None

    def acquire(self) -> None:
        fh = safe_io.open_nofollow_lock(
            self.lock_path,
            mode=0o600,
            create_parent=True,
            blocking=False,
            pid_text=f"{os.getpid()}\n",
        )
        if fh is None:
            raise LockBusyError(f"Lock already held: {self.lock_path}")
        self._fh = fh
        self._fd = fh.fileno()

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        self._fd = None
        if fh is None:
            return
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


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


def append_jsonl(path: str, record: dict[str, Any]) -> None:
    """Append a single compact JSON record to a JSONL file."""
    line = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
    with safe_io.open_nofollow_append(path, create_parent=True) as handle:
        handle.write(line)
        handle.flush()
