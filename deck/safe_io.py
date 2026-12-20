"""Shared stdlib-only symlink-safe file I/O helpers (CWE-59 defense).

All root daemons and lab probes under deck/ use these helpers when opening
lockfiles, appending JSONL logs, performing atomic JSON replacements, or
pre-creating output files under shared directories such as /data/local/.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import tempfile
from typing import Any, IO, Optional


def _ensure_regular_fd(fd: int, path: str) -> None:
    """Verify an open file descriptor refers to a regular file; close on error."""
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "Refusing non-regular file", path)


def _clear_nonblock(fd: int) -> None:
    """Clear O_NONBLOCK on an open regular-file descriptor if set."""
    if not hasattr(os, "O_NONBLOCK"):
        return
    try:
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if flags & os.O_NONBLOCK:
            fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    except OSError:
        pass


def _reject_symlink_or_nonregular(path: str) -> None:
    """Fail closed if path exists as a symlink (ELOOP) or non-regular file (EINVAL)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "Refusing symlink target", path)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "Refusing non-regular target", path)


def open_nofollow_append(
    path: str,
    *,
    mode: int = 0o644,
    encoding: str = "utf-8",
    create_parent: bool = False,
) -> IO[str]:
    """Open a regular file for text append using O_NOFOLLOW and fstat S_ISREG check."""
    abs_path = os.path.abspath(path)
    if create_parent:
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(abs_path, flags, mode)
    _ensure_regular_fd(fd, abs_path)
    _clear_nonblock(fd)
    try:
        return os.fdopen(fd, "a", encoding=encoding)
    except Exception:
        os.close(fd)
        raise


def atomic_write_json_safe(
    path: str,
    payload: Any,
    *,
    indent: Optional[int] = None,
    sort_keys: bool = False,
    trailing_newline: bool = False,
    mode: int = 0o644,
    prefix: str = ".tmp_",
    suffix: str = ".json",
    create_parent: bool = True,
) -> None:
    """Atomically write JSON via mkstemp (O_CREAT|O_EXCL) + fsync + os.replace.

    Refuses symlink targets with OSError(errno.ELOOP) and never opens predictable
    '.tmp' filenames.
    """
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if create_parent and parent:
        os.makedirs(parent, exist_ok=True)
    _reject_symlink_or_nonregular(abs_path)

    tmp_fd, tmp_path = tempfile.mkstemp(
        prefix=prefix, suffix=suffix, dir=parent or "."
    )
    try:
        _ensure_regular_fd(tmp_fd, tmp_path)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=indent, sort_keys=sort_keys)
            if trailing_newline:
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        _reject_symlink_or_nonregular(abs_path)
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def open_nofollow_lock(
    path: str,
    *,
    mode: int = 0o600,
    create_parent: bool = False,
    blocking: bool = False,
    pid_text: Optional[str] = None,
) -> Optional[IO[str]]:
    """Open and flock a lockfile with O_NOFOLLOW, mode 0o600, and S_ISREG check.

    Returns the open file handle on success, or None if blocking=False and another
    process holds the lock (without truncating the lockfile).
    """
    parent = os.path.dirname(path)
    if create_parent:
        if parent:
            os.makedirs(parent, exist_ok=True)
    elif parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)

    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(path, flags, mode)
    _ensure_regular_fd(fd, path)
    _clear_nonblock(fd)
    try:
        lf = os.fdopen(fd, "r+", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise

    lock_op = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(lf, lock_op)
    except OSError as exc:
        lf.close()
        if not blocking and exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise

    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()) if pid_text is None else pid_text)
    lf.flush()
    os.fsync(lf.fileno())
    return lf


def create_nofollow_excl_file(path: str, *, mode: int = 0o644) -> str:
    """Refuse symlinks and atomically pre-create a new regular file (O_CREAT|O_EXCL|O_NOFOLLOW)."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent and os.path.islink(parent):
        raise OSError(errno.ELOOP, "Refusing symlink parent directory", parent)
    if os.path.islink(abs_path):
        raise OSError(errno.ELOOP, "Refusing symlink target", abs_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(abs_path, flags, mode)
    _ensure_regular_fd(fd, abs_path)
    os.close(fd)
    return abs_path
