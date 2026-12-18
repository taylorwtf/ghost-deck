import errno
import fcntl
import logging
import os
import subprocess
import sys
import time

import deck_config

RNDIS_CIDR = deck_config.RNDIS_CIDR
RNDIS_IP = deck_config.RNDIS_IP
LOCK_PATH = os.path.join(deck_config.DECK_DIR, "run", "rndis_keep.lock")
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
    if lock_dir:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        os.chmod(lock_dir, 0o700)

    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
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
    """Bring up rndis0 and ensure RNDIS_CIDR is assigned if the interface exists."""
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

        if RNDIS_IP.encode() not in addr.stdout:
            subprocess.run(
                ["ip", "addr", "add", RNDIS_CIDR, "dev", "rndis0"],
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
    lock_fd = acquire_lock(lock_path)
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
