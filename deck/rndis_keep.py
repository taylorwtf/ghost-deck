import fcntl
import os
import subprocess
import sys
import time

LOCK_PATH = os.environ.get("RNDIS_KEEP_LOCK_PATH", "/tmp/rndis_keep.flock")


def acquire_lock(lock_path=LOCK_PATH):
    lock_fd = open(lock_path, "a+")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.close()
        return None
    except Exception:
        lock_fd.close()
        raise
    return lock_fd


def keep_rndis_once():
    try:
        subprocess.run(["ip", "link", "show", "rndis0"], capture_output=True)
        subprocess.run(["ip", "link", "set", "rndis0", "up"], capture_output=True)
        r = subprocess.run(["ip", "addr", "show", "dev", "rndis0"], capture_output=True)
        if b"10.77.77.2" not in r.stdout:
            subprocess.run(["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                           capture_output=True)
    except Exception:
        pass


def main():
    lock_fd = acquire_lock()
    if lock_fd is None:
        sys.exit(0)
    try:
        while True:
            keep_rndis_once()
            time.sleep(20)
    finally:
        lock_fd.close()


if __name__ == "__main__":
    main()