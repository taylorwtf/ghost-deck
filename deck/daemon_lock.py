#!/usr/bin/env python3
"""Shared non-blocking exclusive flock singleton guard for Ghost Deck daemons.

Follows the repository convention from deck/rndis_keep.py:
- Lockfile directory created with mode 0700 (symlinks refused).
- Lockfile opened with O_CREAT | O_RDWR | O_NOFOLLOW and mode 0600 (symlinks refused).
- Non-blocking exclusive flock (LOCK_EX | LOCK_NB).
- Returns open file descriptor on success (must stay open for process lifetime),
  or None if another instance already holds the lock.
"""

import errno
import fcntl
import os
import stat


def acquire_singleton_lock(default_path, lock_path=None, env_var=None):
    """Acquire a non-blocking exclusive flock on lock_path and write current PID.

    Returns the open file descriptor on success, or None if another instance
    already holds the lock. Raises OSError (e.g. ELOOP) on symlink or
    filesystem errors.
    """
    path = lock_path
    if not path and env_var:
        path = os.environ.get(env_var)
    if not path:
        path = default_path

    lock_dir = os.path.dirname(path)
    if lock_dir:
        if os.path.islink(lock_dir):
            raise OSError(errno.ELOOP, "Refusing symlink lock directory", lock_dir)
        if os.path.lexists(lock_dir):
            if not os.path.isdir(lock_dir):
                raise OSError(errno.ENOTDIR, "Lock directory is not a directory", lock_dir)
        else:
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        if os.path.islink(lock_dir):
            raise OSError(errno.ELOOP, "Refusing symlink lock directory", lock_dir)
        os.chmod(lock_dir, 0o700)

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Refusing non-regular lockfile", path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                os.close(fd)
                return None
            raise

        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return fd
    except Exception:
        os.close(fd)
        raise
