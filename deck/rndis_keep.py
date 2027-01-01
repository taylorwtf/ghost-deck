import errno
import fcntl
import json
import logging
import os
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

LOCK_PATH = "/root/deck/run/rndis_keep.lock"
STATUS_PATH = "/root/deck/run/rndis_keep.status.json"
RNDIS_IFACE = "rndis0"
RNDIS_CIDR = "10.77.77.2/24"
IP_TIMEOUT = 5
POLL_INTERVAL = 20
RECONCILE_INTERVAL = 60
DEBOUNCE_WINDOW = 0.25

# Linux rtnetlink constants (linux/netlink.h, linux/rtnetlink.h, linux/if_link.h, linux/if_addr.h)
RTMGRP_LINK = 0x1
RTMGRP_IPV4_IFADDR = 0x10
NLMSG_NOOP = 1
NLMSG_ERROR = 2
NLMSG_DONE = 3
NLMSG_OVERRUN = 4
RTM_NEWLINK = 16
RTM_DELLINK = 17
RTM_NEWADDR = 20
RTM_DELADDR = 21
IFLA_IFNAME = 3
IFA_LABEL = 3

_NLMSG_HDR_FMT = "=IHHII"
_NLMSG_HDR_SIZE = struct.calcsize(_NLMSG_HDR_FMT)
_IFINFO_HDR_FMT = "=BBHiII"
_IFINFO_HDR_SIZE = struct.calcsize(_IFINFO_HDR_FMT)
_IFADDR_HDR_FMT = "=BBBBI"
_IFADDR_HDR_SIZE = struct.calcsize(_IFADDR_HDR_FMT)
_RTA_HDR_FMT = "=HH"
_RTA_HDR_SIZE = struct.calcsize(_RTA_HDR_FMT)

logger = logging.getLogger("rndis_keep")

_LAST_RECONCILE_RESULT = None


def _align4(length):
    return (length + 3) & ~3


def _decode_bytes(val):
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace")
    return str(val)


def _resolve_status_path(status_path=None, lock_path=None):
    if status_path:
        return status_path
    env_status = os.environ.get("RNDIS_KEEP_STATUS_PATH")
    if env_status:
        return env_status
    resolved_lock = lock_path or os.environ.get("RNDIS_KEEP_LOCK_PATH")
    if resolved_lock and resolved_lock != LOCK_PATH:
        lock_dir = os.path.dirname(resolved_lock)
        if lock_dir:
            return os.path.join(lock_dir, "rndis_keep.status.json")
    return STATUS_PATH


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


def write_status(status, status_path=None):
    """Atomically write a 0600 JSON status file without following symlinks."""
    target = os.path.abspath(status_path or os.environ.get("RNDIS_KEEP_STATUS_PATH", STATUS_PATH))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)

    try:
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "Refusing to overwrite symlink status file", target)
    except FileNotFoundError:
        pass

    base = os.path.basename(target)
    tmp_path = os.path.join(parent, f".{base}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    payload = (json.dumps(status, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def has_exact_cidr(addr_output, cidr=RNDIS_CIDR):
    """Return True only when ip addr output contains an exact IPv4 CIDR match."""
    text = _decode_bytes(addr_output)
    pattern = r"(?:^|\s)inet\s+" + re.escape(cidr) + r"(?:\s|$)"
    return bool(re.search(pattern, text, re.MULTILINE))


def ensure_rndis_interface(timeout=IP_TIMEOUT):
    """Bring up rndis0 and ensure 10.77.77.2/24 is assigned if the interface exists."""
    global _LAST_RECONCILE_RESULT
    _LAST_RECONCILE_RESULT = {
        "state": "ERROR",
        "has_ip": False,
        "recovered": False,
        "error": None,
    }
    try:
        link = subprocess.run(
            ["ip", "link", "show", RNDIS_IFACE],
            capture_output=True,
            timeout=timeout,
        )
        if link.returncode != 0:
            _LAST_RECONCILE_RESULT = {
                "state": "ABSENT",
                "has_ip": False,
                "recovered": False,
                "error": None,
            }
            return False

        link_was_up = bool(re.search(rb"\bstate\s+UP\b", link.stdout or b""))

        up = subprocess.run(
            ["ip", "link", "set", RNDIS_IFACE, "up"],
            capture_output=True,
            timeout=timeout,
        )
        if up.returncode != 0:
            err_detail = _decode_bytes(up.stderr).strip()
            msg = (
                f"'ip link set {RNDIS_IFACE} up' exited with code {up.returncode}"
                + (f": {err_detail}" if err_detail else "")
            )
            logger.warning("rndis_keep: %s", msg)
            _LAST_RECONCILE_RESULT = {
                "state": "ERROR",
                "has_ip": False,
                "recovered": False,
                "error": msg,
            }
            return False

        addr = subprocess.run(
            ["ip", "addr", "show", "dev", RNDIS_IFACE],
            capture_output=True,
            timeout=timeout,
        )
        if addr.returncode != 0:
            err_detail = _decode_bytes(addr.stderr).strip()
            msg = (
                f"'ip addr show dev {RNDIS_IFACE}' exited with code {addr.returncode}"
                + (f": {err_detail}" if err_detail else "")
            )
            logger.warning("rndis_keep: %s", msg)
            _LAST_RECONCILE_RESULT = {
                "state": "ERROR",
                "has_ip": False,
                "recovered": False,
                "error": msg,
            }
            return False

        had_cidr = has_exact_cidr(addr.stdout, RNDIS_CIDR)
        if not had_cidr:
            add = subprocess.run(
                ["ip", "addr", "add", RNDIS_CIDR, "dev", RNDIS_IFACE],
                capture_output=True,
                timeout=timeout,
            )
            if add.returncode != 0:
                err_detail = _decode_bytes(add.stderr).strip()
                msg = (
                    f"'ip addr add {RNDIS_CIDR} dev {RNDIS_IFACE}' exited with code {add.returncode}"
                    + (f": {err_detail}" if err_detail else "")
                )
                logger.warning("rndis_keep: %s", msg)
                _LAST_RECONCILE_RESULT = {
                    "state": "ERROR",
                    "has_ip": False,
                    "recovered": False,
                    "error": msg,
                }
                return False

        _LAST_RECONCILE_RESULT = {
            "state": "UP",
            "has_ip": True,
            "recovered": (not link_was_up) or (not had_cidr),
            "error": None,
        }
        return True
    except subprocess.TimeoutExpired as exc:
        msg = f"command {exc.cmd} timed out after {exc.timeout}s"
        logger.warning("rndis_keep: %s", msg)
        _LAST_RECONCILE_RESULT = {
            "state": "ERROR",
            "has_ip": False,
            "recovered": False,
            "error": msg,
        }
        return False
    except Exception as exc:
        msg = f"unexpected error: {exc}"
        logger.error("rndis_keep: %s", msg)
        _LAST_RECONCILE_RESULT = {
            "state": "ERROR",
            "has_ip": False,
            "recovered": False,
            "error": msg,
        }
        return False


def open_netlink_socket():
    """Open and bind a non-blocking AF_NETLINK (NETLINK_ROUTE) socket.

    Returns the socket on success, or None if AF_NETLINK is unavailable or
    restricted in the current environment.
    """
    af_netlink = getattr(socket, "AF_NETLINK", None)
    netlink_route = getattr(socket, "NETLINK_ROUTE", None)
    if af_netlink is None or netlink_route is None:
        logger.warning("rndis_keep: AF_NETLINK unavailable; falling back to polling")
        return None
    sock = None
    try:
        sock = socket.socket(af_netlink, socket.SOCK_RAW, netlink_route)
        sock.bind((0, RTMGRP_LINK | RTMGRP_IPV4_IFADDR))
        sock.setblocking(False)
        return sock
    except OSError as exc:
        logger.warning(
            "rndis_keep: failed to open AF_NETLINK socket (%s); falling back to %ss polling",
            exc,
            POLL_INTERVAL,
        )
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        return None


def _iter_rtattrs(payload, start_offset):
    """Yield (rta_type, rta_value_bytes) from a netlink attribute stream."""
    offset = start_offset
    end = len(payload)
    while offset + _RTA_HDR_SIZE <= end:
        rta_len, rta_type = struct.unpack_from(_RTA_HDR_FMT, payload, offset)
        if rta_len < _RTA_HDR_SIZE or offset + rta_len > end:
            break
        yield rta_type, payload[offset + _RTA_HDR_SIZE : offset + rta_len]
        step = _align4(rta_len)
        if step <= 0:
            break
        offset += step


def _decode_cstr(raw):
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("utf-8", "replace")


def parse_netlink_messages(
    data,
    iface=RNDIS_IFACE,
    rndis_ifindex=None,
    if_indextoname=socket.if_indextoname,
):
    """Parse raw NETLINK_ROUTE datagram bytes.

    Returns (relevant, overrun, updated_ifindex).
    """
    relevant = False
    overrun = False
    known_idx = rndis_ifindex
    offset = 0
    total = len(data)

    while offset + _NLMSG_HDR_SIZE <= total:
        nlmsg_len, nlmsg_type, _flags, _seq, _pid = struct.unpack_from(
            _NLMSG_HDR_FMT, data, offset
        )
        if nlmsg_len < _NLMSG_HDR_SIZE or offset + nlmsg_len > total:
            break
        msg = data[offset : offset + nlmsg_len]
        offset += _align4(nlmsg_len)

        if nlmsg_type == NLMSG_OVERRUN:
            overrun = True
            continue
        if nlmsg_type in (NLMSG_NOOP, NLMSG_ERROR, NLMSG_DONE):
            continue

        if nlmsg_type in (RTM_NEWLINK, RTM_DELLINK):
            if len(msg) < _NLMSG_HDR_SIZE + _IFINFO_HDR_SIZE:
                continue
            _fam, _pad, _type, ifi_index, _ifi_flags, _ifi_change = struct.unpack_from(
                _IFINFO_HDR_FMT, msg, _NLMSG_HDR_SIZE
            )
            ifname = None
            for rta_type, rta_val in _iter_rtattrs(msg, _NLMSG_HDR_SIZE + _IFINFO_HDR_SIZE):
                if rta_type == IFLA_IFNAME:
                    ifname = _decode_cstr(rta_val)
                    break

            matched = False
            if ifname is not None:
                matched = ifname == iface
            elif known_idx is not None and ifi_index == known_idx:
                matched = True
            else:
                try:
                    matched = if_indextoname(ifi_index) == iface
                except OSError:
                    matched = False

            if matched:
                relevant = True
                known_idx = None if nlmsg_type == RTM_DELLINK else ifi_index

        elif nlmsg_type in (RTM_NEWADDR, RTM_DELADDR):
            if len(msg) < _NLMSG_HDR_SIZE + _IFADDR_HDR_SIZE:
                continue
            _fam, _plen, _aflags, _scope, ifa_index = struct.unpack_from(
                _IFADDR_HDR_FMT, msg, _NLMSG_HDR_SIZE
            )
            label = None
            for rta_type, rta_val in _iter_rtattrs(msg, _NLMSG_HDR_SIZE + _IFADDR_HDR_SIZE):
                if rta_type == IFA_LABEL:
                    label = _decode_cstr(rta_val)
                    break

            matched = False
            if label is not None:
                matched = label == iface or label.startswith(iface + ":")
            elif known_idx is not None and ifa_index == known_idx:
                matched = True
            else:
                try:
                    matched = if_indextoname(ifa_index) == iface
                except OSError:
                    matched = False

            if matched:
                relevant = True
                if known_idx is None:
                    known_idx = ifa_index

    return relevant, overrun, known_idx


def _lookup_ifindex(iface=RNDIS_IFACE):
    try:
        return socket.if_nametoindex(iface)
    except OSError:
        return None


def main(
    lock_path=None,
    poll_interval=POLL_INTERVAL,
    timeout=IP_TIMEOUT,
    status_path=None,
    reconcile_interval=RECONCILE_INTERVAL,
    debounce_window=DEBOUNCE_WINDOW,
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

    resolved_status_path = _resolve_status_path(status_path=status_path, lock_path=lock_path)
    nl_sock = open_netlink_socket()
    mode = "netlink" if nl_sock is not None else "poll_fallback"
    loop_interval = reconcile_interval if nl_sock is not None else poll_interval

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    stop_flag = [False]
    prev_handlers = {}

    def _handle_signal(_signum, _frame):
        stop_flag[0] = True
        try:
            os.write(wake_w, b"\x01")
        except OSError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    recovery_count = 0
    rndis_ifindex = _lookup_ifindex(RNDIS_IFACE)

    def _run_reconcile():
        nonlocal recovery_count, rndis_ifindex
        global _LAST_RECONCILE_RESULT
        _LAST_RECONCILE_RESULT = None
        ok = ensure_rndis_interface(timeout=timeout)
        detail = _LAST_RECONCILE_RESULT
        if detail is None:
            state = "UP" if ok else "ERROR"
            has_ip = bool(ok)
            recovered = bool(ok)
            last_error = None if ok else "reconciliation failed"
        else:
            state = detail["state"]
            has_ip = bool(detail["has_ip"])
            recovered = bool(detail["recovered"])
            last_error = detail["error"]

        if ok and recovered:
            recovery_count += 1
        if ok:
            idx = _lookup_ifindex(RNDIS_IFACE)
            if idx is not None:
                rndis_ifindex = idx

        status_doc = {
            "iface": RNDIS_IFACE,
            "cidr": RNDIS_CIDR,
            "state": state,
            "mode": mode,
            "has_ip": has_ip,
            "recovery_count": recovery_count,
            "last_reconcile_ts": time.time(),
            "last_error": last_error,
            "pid": os.getpid(),
        }
        try:
            write_status(status_doc, status_path=resolved_status_path)
        except OSError as exc:
            logger.warning("rndis_keep: failed to write status file: %s", exc)
        return ok

    try:
        # Immediate reconciliation pass on startup
        _run_reconcile()
        next_reconcile = time.monotonic() + loop_interval
        pending_reconcile_at = None

        while not stop_flag[0]:
            now = time.monotonic()
            if pending_reconcile_at is not None and now >= pending_reconcile_at:
                _run_reconcile()
                pending_reconcile_at = None
                next_reconcile = time.monotonic() + loop_interval
                continue
            if now >= next_reconcile:
                _run_reconcile()
                pending_reconcile_at = None
                next_reconcile = time.monotonic() + loop_interval
                continue

            target_deadline = next_reconcile
            if pending_reconcile_at is not None and pending_reconcile_at < target_deadline:
                target_deadline = pending_reconcile_at
            wait = max(0.0, target_deadline - now)

            read_fds = [wake_r]
            if nl_sock is not None:
                read_fds.append(nl_sock)

            try:
                readable, _, _ = select.select(read_fds, [], [], wait)
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise

            if wake_r in readable:
                try:
                    while os.read(wake_r, 64):
                        pass
                except OSError:
                    pass
                if stop_flag[0]:
                    break

            if nl_sock is not None and nl_sock in readable:
                relevant_event = False
                overflow = False
                while True:
                    try:
                        packet = nl_sock.recv(65536)
                    except BlockingIOError:
                        break
                    except OSError as exc:
                        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                            break
                        if exc.errno == errno.ENOBUFS:
                            logger.warning(
                                "rndis_keep: netlink socket buffer overflow (ENOBUFS); running reconciliation"
                            )
                            overflow = True
                            break
                        logger.warning("rndis_keep: netlink recv error: %s", exc)
                        break

                    if not packet:
                        break
                    rel, ovr, rndis_ifindex = parse_netlink_messages(
                        packet,
                        iface=RNDIS_IFACE,
                        rndis_ifindex=rndis_ifindex,
                    )
                    if rel:
                        relevant_event = True
                    if ovr:
                        logger.warning(
                            "rndis_keep: netlink NLMSG_OVERRUN received; running reconciliation"
                        )
                        overflow = True

                if overflow:
                    _run_reconcile()
                    pending_reconcile_at = None
                    next_reconcile = time.monotonic() + loop_interval
                elif relevant_event:
                    if debounce_window <= 0:
                        _run_reconcile()
                        pending_reconcile_at = None
                        next_reconcile = time.monotonic() + loop_interval
                    elif pending_reconcile_at is None:
                        pending_reconcile_at = time.monotonic() + debounce_window

        return 0
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        if nl_sock is not None:
            try:
                nl_sock.close()
            except OSError:
                pass
        for fd in (wake_r, wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
