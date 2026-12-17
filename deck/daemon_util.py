"""daemon_util.py — shared single-instance locks, atomic JSON writes, and shutdown handling.

Uses only the Python 3 standard library so it runs inside the offline chroot
with no additional packages.
"""
import fcntl
import json
import os
import signal
import sys
import tempfile


def acquire_lock(name, lock_dir="/root/deck/run"):
    """Acquire an exclusive non-blocking lockfile for a daemon.

    Creates ``lock_dir`` with mode 0o700, opens ``<lock_dir>/<name>.lock`` with
    ``O_CREAT | O_RDWR | O_NOFOLLOW`` and mode 0o600, and calls
    ``fcntl.flock(fd, LOCK_EX | LOCK_NB)`` before truncating or writing the PID.

    If another instance holds the lock (``BlockingIOError`` / ``OSError`` from
    ``flock``), closes the descriptor, logs a brief message, and exits with
    status 0 without modifying the file.

    Returns the open file object; callers must keep a reference to it for the
    full process lifetime so garbage collection does not close the descriptor
    and release the lock.
    """
    os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass

    lock_path = os.path.join(lock_dir, "%s.lock" % name)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        os.close(fd)
        print("[%s] another instance holds %s — exiting" % (name, lock_path), flush=True)
        sys.exit(0)

    fh = os.fdopen(fd, "r+")
    fh.seek(0)
    fh.truncate(0)
    fh.write("%d\n" % os.getpid())
    fh.flush()
    return fh


def atomic_write_json(path, data):
    """Atomically write JSON data to ``path`` via a unique temp file + fsync + replace.

    Removes the temporary file if any error occurs before ``os.replace()``.
    """
    abs_path = os.path.abspath(path)
    dir_name = os.path.dirname(abs_path)
    base_name = os.path.basename(abs_path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dir_name,
            prefix=".%s." % base_name,
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(data, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def install_shutdown_handler(on_shutdown=None):
    """Register SIGTERM and SIGINT handlers for clean loop exit.

    When SIGTERM or SIGINT is received, marks shutdown as requested and invokes
    ``on_shutdown()`` once (if provided). Returns a zero-argument callable that
    returns ``True`` once shutdown has been triggered.
    """
    state = {"stop": False}

    def _handle(signum, frame):
        if state["stop"]:
            return
        state["stop"] = True
        if on_shutdown is not None:
            on_shutdown()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    return lambda: state["stop"]
