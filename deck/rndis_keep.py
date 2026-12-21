import errno
import fcntl
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time

LOCK_PATH = "/root/deck/run/rndis_keep.lock"
STATUS_PATH = "/root/deck/run/rndis_keep.status.json"
RNDIS_IFACE = "rndis0"
RNDIS_CIDR = "10.77.77.2/24"
IP_TIMEOUT = 5
POLL_INTERVAL = 20

logger = logging.getLogger("rndis_keep")
_LAST_SUCCESS_TS = {}


def _decode_text(raw):
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def has_exact_ipv4_cidr(addr_output, cidr=RNDIS_CIDR):
    """Return True iff ip addr output contains an exact IPv4 `inet <cidr>` entry."""
    text = _decode_text(addr_output)
    pattern = r"(?:^|\s)inet\s+" + re.escape(cidr) + r"(?=\s|$)"
    return re.search(pattern, text, flags=re.MULTILINE) is not None


def _resolve_status_path(status_path=None):
    return status_path or os.environ.get("RNDIS_KEEP_STATUS_PATH", STATUS_PATH)


def write_status(payload, status_path=None):
    """Atomically write a 0600 JSON status file without following symlinks."""
    path = _resolve_status_path(status_path)
    status_dir = os.path.dirname(path)
    if status_dir:
        if os.path.islink(status_dir):
            raise OSError(errno.ELOOP, "status directory is a symlink", status_dir)
        os.makedirs(status_dir, mode=0o700, exist_ok=True)
        os.chmod(status_dir, 0o700)

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "status file is a symlink", path)

    data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    tmp_name = f".{os.path.basename(path)}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path = os.path.join(status_dir, tmp_name) if status_dir else tmp_name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = None
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        total = 0
        while total < len(view):
            total += os.write(fd, view[total:])
        os.fsync(fd)
        os.close(fd)
        fd = None

        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "status file is a symlink", path)

        os.replace(tmp_path, path)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _record_status(
    interface_present,
    cidr_present,
    ok,
    last_error=None,
    status_path=None,
):
    now = time.time()
    resolved = _resolve_status_path(status_path)
    if ok:
        _LAST_SUCCESS_TS[resolved] = now
    payload = {
        "ts": now,
        "interface": RNDIS_IFACE,
        "cidr": RNDIS_CIDR,
        "interface_present": bool(interface_present),
        "cidr_present": bool(cidr_present),
        "ok": bool(ok),
        "last_success_ts": _LAST_SUCCESS_TS.get(resolved),
        "last_error": last_error,
        "pid": os.getpid(),
    }
    try:
        write_status(payload, status_path=resolved)
    except OSError as exc:
        logger.warning("rndis_keep: failed to write status file %s: %s", resolved, exc)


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

    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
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


def ensure_rndis_interface(timeout=IP_TIMEOUT, status_path=None):
    """Bring up rndis0 and ensure 10.77.77.2/24 is assigned if the interface exists."""
    iface_present = False
    try:
        link = subprocess.run(
            ["ip", "link", "show", RNDIS_IFACE],
            capture_output=True,
            timeout=timeout,
        )
        if link.returncode != 0:
            err_detail = _decode_text(link.stderr).strip() or (
                f"ip link show {RNDIS_IFACE} exited with code {link.returncode}"
            )
            _record_status(
                interface_present=False,
                cidr_present=False,
                ok=False,
                last_error=err_detail,
                status_path=status_path,
            )
            return False

        iface_present = True
        up = subprocess.run(
            ["ip", "link", "set", RNDIS_IFACE, "up"],
            capture_output=True,
            timeout=timeout,
        )
        if up.returncode != 0:
            stderr_text = _decode_text(up.stderr).strip()
            err_msg = (
                f"'ip link set {RNDIS_IFACE} up' exited with code {up.returncode}"
                + (f": {stderr_text}" if stderr_text else "")
            )
            logger.warning("rndis_keep: %s", err_msg)
            _record_status(
                interface_present=True,
                cidr_present=False,
                ok=False,
                last_error=err_msg,
                status_path=status_path,
            )
            return False

        addr = subprocess.run(
            ["ip", "addr", "show", "dev", RNDIS_IFACE],
            capture_output=True,
            timeout=timeout,
        )
        if addr.returncode != 0:
            stderr_text = _decode_text(addr.stderr).strip()
            err_msg = (
                f"'ip addr show dev {RNDIS_IFACE}' exited with code {addr.returncode}"
                + (f": {stderr_text}" if stderr_text else "")
            )
            logger.warning("rndis_keep: %s", err_msg)
            _record_status(
                interface_present=True,
                cidr_present=False,
                ok=False,
                last_error=err_msg,
                status_path=status_path,
            )
            return False

        if not has_exact_ipv4_cidr(addr.stdout, RNDIS_CIDR):
            add = subprocess.run(
                ["ip", "addr", "add", RNDIS_CIDR, "dev", RNDIS_IFACE],
                capture_output=True,
                timeout=timeout,
            )
            if add.returncode != 0:
                stderr_text = _decode_text(add.stderr).strip()
                race_resolved = False
                if "file exists" in stderr_text.lower():
                    recheck = subprocess.run(
                        ["ip", "addr", "show", "dev", RNDIS_IFACE],
                        capture_output=True,
                        timeout=timeout,
                    )
                    if recheck.returncode == 0 and has_exact_ipv4_cidr(
                        recheck.stdout, RNDIS_CIDR
                    ):
                        race_resolved = True
                if not race_resolved:
                    err_msg = (
                        f"'ip addr add {RNDIS_CIDR} dev {RNDIS_IFACE}' exited with code {add.returncode}"
                        + (f": {stderr_text}" if stderr_text else "")
                    )
                    logger.warning("rndis_keep: %s", err_msg)
                    _record_status(
                        interface_present=True,
                        cidr_present=False,
                        ok=False,
                        last_error=err_msg,
                        status_path=status_path,
                    )
                    return False

        _record_status(
            interface_present=True,
            cidr_present=True,
            ok=True,
            last_error=None,
            status_path=status_path,
        )
        return True
    except subprocess.TimeoutExpired as exc:
        err_msg = f"command {exc.cmd} timed out after {exc.timeout}s"
        logger.warning("rndis_keep: %s", err_msg)
        _record_status(
            interface_present=iface_present,
            cidr_present=False,
            ok=False,
            last_error=err_msg,
            status_path=status_path,
        )
        return False
    except Exception as exc:
        err_msg = f"unexpected error: {exc}"
        logger.error("rndis_keep: %s", err_msg)
        _record_status(
            interface_present=iface_present,
            cidr_present=False,
            ok=False,
            last_error=err_msg,
            status_path=status_path,
        )
        return False


def main(
    lock_path=None,
    poll_interval=POLL_INTERVAL,
    timeout=IP_TIMEOUT,
    status_path=None,
):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        lock_fd = acquire_lock(lock_path)
    except OSError as exc:
        logger.error("rndis_keep: failed to open lockfile: %s", exc)
        return 1
    if lock_fd is None:
        return 0

    stop_event = threading.Event()

    def _handle_stop(signum, _frame):
        logger.info("rndis_keep: received signal %s, shutting down", signum)
        stop_event.set()

    prev_handlers = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_stop)
        except (OSError, ValueError):
            pass

    try:
        while not stop_event.is_set():
            ensure_rndis_interface(timeout=timeout, status_path=status_path)
            if stop_event.wait(poll_interval):
                break
        return 0
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())