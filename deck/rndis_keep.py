import errno
import fcntl
import logging
import os
import subprocess
import sys
import time

LOCK_PATH = "/root/deck/run/rndis_keep.lock"
IP_TIMEOUT = 5
POLL_INTERVAL = 20

logger = logging.getLogger("rndis_keep")


def acquire_lock(lock_path=None):
    """Acquire a non-blocking kernel flock on lock_path and write the current PID.

    Returns the open lock file descriptor (which must remain open for the lifetime
    of the process so the kernel releases it automatically on exit or crash), or
    None if another instance already holds the lock.
    """
    path = lock_path or os.environ.get("RNDIS_KEEP_LOCK_PATH", LOCK_PATH)
    lock_dir = os.path.dirname(path)
    if lock_dir and lock_dir != os.sep:
        lock_dir = lock_dir.rstrip(os.sep)
    if lock_dir:
        if os.path.islink(lock_dir):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), lock_dir)
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        dir_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        dir_fd = os.open(lock_dir, dir_flags)
        try:
            os.fchmod(dir_fd, 0o700)
        finally:
            os.close(dir_fd)

    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, open_flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                os.close(fd)
                return None
            raise

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return fd
    except Exception:
        os.close(fd)
        raise


def ensure_rndis_interface(timeout=IP_TIMEOUT):
    """Bring up rndis0 and ensure 10.77.77.2/24 is assigned if the interface exists."""
    try:
        link = subprocess.run(
            ["ip", "link", "show", "rndis0"],
            capture_output=True,
            timeout=timeout,
        )
        if link.returncode != 0:
            return False

        subprocess.run(
            ["ip", "link", "set", "rndis0", "up"],
            capture_output=True,
            timeout=timeout,
        )
        addr = subprocess.run(
            ["ip", "addr", "show", "dev", "rndis0"],
            capture_output=True,
            timeout=timeout,
        )
        if addr.returncode != 0:
            logger.warning(
                "rndis_keep: 'ip addr show dev rndis0' exited with code %s",
                addr.returncode,
            )
            return False

        if b"10.77.77.2" not in addr.stdout:
            subprocess.run(
                ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                capture_output=True,
                timeout=timeout,
            )
        return True
    except subprocess.TimeoutExpired as exc:
        logger.warning(
            "rndis_keep: command %s timed out after %ss",
            exc.cmd,
            exc.timeout,
        )
        return False
    except Exception as exc:
        logger.error("rndis_keep: unexpected error: %s", exc)
        return False


def main(lock_path=None, poll_interval=POLL_INTERVAL, timeout=IP_TIMEOUT):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        lock_fd = acquire_lock(lock_path)
    except OSError as exc:
        logger.error("rndis_keep: failed to acquire lock: %s", exc)
        return 1
    if lock_fd is None:
        return 0

    try:
        while True:
            ensure_rndis_interface(timeout=timeout)
            time.sleep(poll_interval)
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())