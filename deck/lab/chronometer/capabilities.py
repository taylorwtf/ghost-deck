"""Non-destructive kernel and chroot timekeeping capability probe.

Probes:
- ``/proc/self/status`` for ``CAP_SYS_TIME`` (bit 25), ``CAP_NET_BIND_SERVICE``
  (bit 10), and ``Seccomp`` mode.
- ``adjtimex(2)`` with ``modes=0`` (read-only query).
- ``clock_adjtime(2)`` on ``CLOCK_REALTIME`` with ``modes=0`` (read-only query).
- ``/dev/rtc0`` read access via ``RTC_RD_TIME`` ioctl and non-destructive write
  permission check via ``open(O_RDWR)`` (never calls ``RTC_SET_TIME``).

Records exact ``errno`` values on failure without crashing or altering production
daemons.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import stat
import struct
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple, Union

from . import (
    CAP_NET_BIND_SERVICE,
    CAP_SYS_TIME,
    DEFAULT_RTC_PATH,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from .io_utils import errno_name, rtc_tuple_to_epoch, utc_iso

# Linux clock ID and adjtimex mode/status flags (include/uapi/linux/timex.h)
CLOCK_REALTIME = 0
ADJ_OFFSET = 0x0001
ADJ_FREQUENCY = 0x0002
ADJ_STATUS = 0x0010
ADJ_TIMECONST = 0x0020
ADJ_MICRO = 0x1000
ADJ_NANO = 0x2000
ADJ_OFFSET_SINGLESHOT = 0x8001
ADJ_OFFSET_SS_READ = 0xA001
STA_PLL = 0x0001
STA_UNSYNC = 0x0040

# Linux RTC_RD_TIME ioctl: _IOR('p', 0x09, struct rtc_time) where sizeof(rtc_time) == 36
RTC_RD_TIME = 0x80247009
RTC_TIME_STRUCT_FMT = "<9i"
RTC_TIME_STRUCT_SIZE = struct.calcsize(RTC_TIME_STRUCT_FMT)

# Upper bound for /proc/self/status reads (procfs files report st_size == 0)
MAX_PROC_STATUS_BYTES = 65536


class Timeval(ctypes.Structure):
    """Linux ``struct timeval`` (64-bit x86_64 / aarch64 ABI)."""

    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_long),
    ]


class Timex(ctypes.Structure):
    """Linux ``struct timex`` (208 bytes on 64-bit x86_64 and aarch64)."""

    _fields_ = [
        ("modes", ctypes.c_uint),
        ("offset", ctypes.c_long),
        ("freq", ctypes.c_long),
        ("maxerror", ctypes.c_long),
        ("esterror", ctypes.c_long),
        ("status", ctypes.c_int),
        ("constant", ctypes.c_long),
        ("precision", ctypes.c_long),
        ("tolerance", ctypes.c_long),
        ("time", Timeval),
        ("tick", ctypes.c_long),
        ("ppsfreq", ctypes.c_long),
        ("jitter", ctypes.c_long),
        ("shift", ctypes.c_int),
        ("stabil", ctypes.c_long),
        ("jitcnt", ctypes.c_long),
        ("calcnt", ctypes.c_long),
        ("errcnt", ctypes.c_long),
        ("stbcnt", ctypes.c_long),
        ("tai", ctypes.c_int),
        ("_pad", ctypes.c_int * 11),
    ]


def load_libc() -> Optional[ctypes.CDLL]:
    """Load standard C library with ``use_errno=True``."""
    for name in ("libc.so.6", "libc.so", None):
        try:
            return ctypes.CDLL(name, use_errno=True)
        except OSError:
            continue
    return None


def parse_proc_status_capabilities(text: str) -> Dict[str, Any]:
    """Parse ``CapEff``, ``CapPrm``, ``CapBnd``, and ``Seccomp`` from ``/proc/self/status``."""
    fields: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        fields[key.strip()] = val.strip()

    def _parse_hex(name: str) -> Optional[int]:
        raw = fields.get(name)
        if not raw:
            return None
        try:
            return int(raw.split()[0], 16)
        except ValueError:
            return None

    cap_eff = _parse_hex("CapEff")
    cap_prm = _parse_hex("CapPrm")
    cap_bnd = _parse_hex("CapBnd")

    seccomp_raw = fields.get("Seccomp")
    seccomp_mode: Optional[int] = None
    if seccomp_raw is not None:
        try:
            seccomp_mode = int(seccomp_raw.split()[0])
        except ValueError:
            seccomp_mode = None

    has_sys_time = bool(cap_eff is not None and (cap_eff & (1 << CAP_SYS_TIME)))
    has_net_bind = bool(cap_eff is not None and (cap_eff & (1 << CAP_NET_BIND_SERVICE)))

    return {
        "ok": cap_eff is not None,
        "errno": 0 if cap_eff is not None else errno.EINVAL,
        "errno_name": None if cap_eff is not None else "EINVAL",
        "cap_eff_hex": fields.get("CapEff"),
        "cap_prm_hex": fields.get("CapPrm"),
        "cap_bnd_hex": fields.get("CapBnd"),
        "cap_sys_time": has_sys_time,
        "cap_net_bind_service": has_net_bind,
        "seccomp_mode": seccomp_mode,
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
    }


def _proc_cap_error(code: int) -> Dict[str, Any]:
    return {
        "ok": False,
        "errno": code,
        "errno_name": errno_name(code),
        "cap_eff_hex": None,
        "cap_prm_hex": None,
        "cap_bnd_hex": None,
        "cap_sys_time": False,
        "cap_net_bind_service": False,
        "seccomp_mode": None,
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
    }


def probe_proc_capabilities(
    proc_status_path: Union[str, Path] = "/proc/self/status",
) -> Dict[str, Any]:
    """Read and parse capability bitmasks from ``/proc/self/status``."""
    path_str = os.fspath(proc_status_path)
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd: Optional[int] = None
    try:
        fd = os.open(path_str, open_flags)
        fd_st = os.fstat(fd)
        if not stat.S_ISREG(fd_st.st_mode):
            return _proc_cap_error(errno.EINVAL)
        if fd_st.st_size > MAX_PROC_STATUS_BYTES:
            return _proc_cap_error(errno.EFBIG)

        chunks = []
        total = 0
        while True:
            remaining = MAX_PROC_STATUS_BYTES - total
            chunk = os.read(fd, min(4096, remaining + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PROC_STATUS_BYTES:
                return _proc_cap_error(errno.EFBIG)
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8", errors="replace")
    except OSError as exc:
        code = exc.errno or errno.EIO
        return _proc_cap_error(code)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return parse_proc_status_capabilities(text)


def probe_adjtimex(
    libc: Optional[Any] = None,
) -> Dict[str, Any]:
    """Perform a non-destructive ``adjtimex(2)`` read-only probe (``modes=0``)."""
    lib = load_libc() if libc is None else libc
    if lib is None or not hasattr(lib, "adjtimex"):
        return {
            "supported": False,
            "rc": -1,
            "errno": errno.ENOSYS,
            "errno_name": "ENOSYS",
            "tick": None,
            "freq": None,
            "status": None,
        }

    tx = Timex()
    tx.modes = 0
    ctypes.set_errno(0)
    try:
        rc = int(lib.adjtimex(ctypes.byref(tx)))
        err = ctypes.get_errno() if rc < 0 else 0
    except OSError as exc:
        rc = -1
        err = exc.errno or errno.EPERM

    if rc < 0:
        err = err or errno.EPERM
        return {
            "supported": False,
            "rc": rc,
            "errno": err,
            "errno_name": errno_name(err),
            "tick": None,
            "freq": None,
            "status": None,
        }

    return {
        "supported": True,
        "rc": rc,
        "errno": 0,
        "errno_name": None,
        "tick": int(tx.tick),
        "freq": int(tx.freq),
        "status": int(tx.status),
    }


def probe_clock_adjtime(
    libc: Optional[Any] = None,
    clock_id: int = CLOCK_REALTIME,
) -> Dict[str, Any]:
    """Perform a non-destructive ``clock_adjtime(2)`` read-only probe (``modes=0``)."""
    lib = load_libc() if libc is None else libc
    if lib is None or not hasattr(lib, "clock_adjtime"):
        return {
            "supported": False,
            "clock_id": clock_id,
            "rc": -1,
            "errno": errno.ENOSYS,
            "errno_name": "ENOSYS",
            "tick": None,
            "freq": None,
            "status": None,
        }

    tx = Timex()
    tx.modes = 0
    ctypes.set_errno(0)
    try:
        rc = int(lib.clock_adjtime(ctypes.c_int(clock_id), ctypes.byref(tx)))
        err = ctypes.get_errno() if rc < 0 else 0
    except OSError as exc:
        rc = -1
        err = exc.errno or errno.EPERM

    if rc < 0:
        err = err or errno.EPERM
        return {
            "supported": False,
            "clock_id": clock_id,
            "rc": rc,
            "errno": err,
            "errno_name": errno_name(err),
            "tick": None,
            "freq": None,
            "status": None,
        }

    return {
        "supported": True,
        "clock_id": clock_id,
        "rc": rc,
        "errno": 0,
        "errno_name": None,
        "tick": int(tx.tick),
        "freq": int(tx.freq),
        "status": int(tx.status),
    }


def decode_rtc_time_bytes(raw: bytes) -> Optional[Tuple[float, str]]:
    """Decode 36-byte Linux ``struct rtc_time`` into ``(epoch_s, utc_iso)``."""
    if len(raw) < RTC_TIME_STRUCT_SIZE:
        return None
    tm_sec, tm_min, tm_hour, tm_mday, tm_mon, tm_year, _wday, _yday, _isdst = struct.unpack(
        RTC_TIME_STRUCT_FMT, raw[:RTC_TIME_STRUCT_SIZE]
    )
    year = tm_year + 1900
    month = tm_mon + 1
    epoch = rtc_tuple_to_epoch(year, month, tm_mday, tm_hour, tm_min, tm_sec)
    if epoch is None:
        return None
    return epoch, utc_iso(epoch)


def read_rtc_time(
    rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
    ioctl_fn: Callable[..., Any] = fcntl.ioctl,
) -> Dict[str, Any]:
    """Read current UTC time from ``/dev/rtc0`` via ``RTC_RD_TIME`` ioctl."""
    path_str = str(rtc_path)
    fd: Optional[int] = None
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, open_flags)
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            return {
                "ok": False,
                "errno": errno.ENOTTY,
                "errno_name": "ENOTTY",
                "rtc_epoch": None,
                "rtc_utc": None,
            }
        buf = bytearray(RTC_TIME_STRUCT_SIZE)
        ioctl_fn(fd, RTC_RD_TIME, buf, True)
        decoded = decode_rtc_time_bytes(bytes(buf))
        if decoded is None:
            return {
                "ok": False,
                "errno": errno.EINVAL,
                "errno_name": "EINVAL",
                "rtc_epoch": None,
                "rtc_utc": None,
            }
        epoch, iso = decoded
        return {
            "ok": True,
            "errno": 0,
            "errno_name": None,
            "rtc_epoch": epoch,
            "rtc_utc": iso,
        }
    except OSError as exc:
        code = exc.errno or errno.EIO
        return {
            "ok": False,
            "errno": code,
            "errno_name": errno_name(code),
            "rtc_epoch": None,
            "rtc_utc": None,
        }
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def probe_rtc(
    rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
    ioctl_fn: Callable[..., Any] = fcntl.ioctl,
) -> Dict[str, Any]:
    """Non-destructively probe ``/dev/rtc0`` read (``RTC_RD_TIME``) and write permission."""
    path_str = str(rtc_path)
    exists = os.path.exists(path_str)
    read_res = read_rtc_time(path_str, ioctl_fn=ioctl_fn)

    write_ok = False
    write_err = 0
    fd: Optional[int] = None
    write_flags = os.O_RDWR | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, write_flags)
        if stat.S_ISCHR(os.fstat(fd).st_mode):
            write_ok = True
        else:
            write_err = errno.ENOTTY
    except OSError as exc:
        write_err = exc.errno or errno.EACCES
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    return {
        "path": path_str,
        "exists": exists,
        "read_ok": bool(read_res["ok"]),
        "read_errno": read_res["errno"],
        "read_errno_name": read_res["errno_name"],
        "rtc_utc": read_res["rtc_utc"],
        "write_ok": write_ok,
        "write_errno": write_err,
        "write_errno_name": errno_name(write_err),
    }


def run_capability_probe(
    proc_status_path: Union[str, Path] = "/proc/self/status",
    rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
    libc: Optional[Any] = None,
    ioctl_fn: Callable[..., Any] = fcntl.ioctl,
) -> Dict[str, Any]:
    """Run all non-destructive timekeeping capability probes and return structured report."""
    proc_caps = probe_proc_capabilities(proc_status_path=proc_status_path)
    adjtimex_res = probe_adjtimex(libc=libc)
    clock_adjtime_res = probe_clock_adjtime(libc=libc)
    rtc_res = probe_rtc(rtc_path=rtc_path, ioctl_fn=ioctl_fn)

    syscall_ok = bool(adjtimex_res["supported"] or clock_adjtime_res["supported"])
    can_discipline = bool(proc_caps["cap_sys_time"] and syscall_ok)
    can_bind_privileged_ntp = bool(
        proc_caps["cap_net_bind_service"] or proc_caps.get("euid") == 0
    )

    return {
        "ts": round(time.time(), 3),
        "utc_time": utc_iso(),
        "proc_capabilities": proc_caps,
        "adjtimex": adjtimex_res,
        "clock_adjtime": clock_adjtime_res,
        "rtc": rtc_res,
        "can_discipline": can_discipline,
        "can_bind_privileged_ntp": can_bind_privileged_ntp,
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }
