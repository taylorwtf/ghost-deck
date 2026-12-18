#!/usr/bin/env python3
"""Shared single-instance flock helper for Ghost Deck daemons.

Uses only Python 3 standard library modules (errno, fcntl, os, sys) so it adds
zero runtime dependencies inside the chroot.
"""
import errno
import fcntl
import os
import sys

DEFAULT_LOCK_DIR = "/root/deck/run"


def acquire_daemon_lock(name, lock_dir=None):
    """Acquire an exclusive non-blocking flock for daemon *name*.

    Opens ``<lock_dir>/<name>.lock`` without truncating, acquires an exclusive
    ``fcntl.flock`` lock, and only then truncates and writes the current PID.
    On lock contention, closes the descriptor, logs a single line naming the
    lockfile, and exits with status 0.

    Returns the open file handle, which the caller must retain for the lifetime
    of the daemon process. Lockfiles are never unlinked on exit so concurrent
    processes always contend on the same inode.
    """
    if not name or os.sep in name or (os.altsep and os.altsep in name) or name in (".", ".."):
        raise ValueError(f"Invalid daemon lock name: {name!r}")

    target_dir = lock_dir or os.environ.get("DECK_LOCK_DIR") or DEFAULT_LOCK_DIR
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    if os.stat(target_dir).st_uid == os.geteuid():
        os.chmod(target_dir, 0o700)

    filename = name if name.endswith(".lock") else f"{name}.lock"
    lock_path = os.path.join(target_dir, filename)

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                os.close(fd)
                fd = -1
                print(f"[{name}] another instance holds {lock_path} — exiting", flush=True)
                sys.exit(0)
            raise

        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        fh = os.fdopen(fd, "r+", encoding="ascii")
        fd = -1
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise

    try:
        fh.write(f"{os.getpid()}\n")
        fh.flush()
    except BaseException:
        try:
            fh.close()
        except OSError:
            pass
        raise

    return fh
