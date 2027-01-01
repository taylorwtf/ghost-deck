#!/usr/bin/env python3
"""ADB-safe zero-rebuild con_mode=4 monitor-mode probe for TB-X704V prima 3.18.140.

Tests whether the stock Lenovo Tab 4 10 Plus (TB-X704V, MSM8953) ``prima``
Wi-Fi driver accepts ``con_mode=4`` (monitor mode) via
``/sys/module/wlan/parameters/con_mode`` without rebuilding or flashing the
kernel.

Guardrails:
- Explicit opt-in & dry-run by default: requires ``DECK_LAB_KERNEL_TIER1=1``
  and ``--execute`` before writing to ``con_mode``. Without ``--execute``,
  runs read-only preflight checks and returns ``STANDBY``.
- USB ADB transport pre-check: refuses to toggle ``con_mode=4`` if the session
  is running over Wi-Fi SSH or if USB ADB connectivity is not verified, because
  switching ``prima`` to monitor mode drops LAN Wi-Fi.
- Guaranteed restoration: wraps the ``con_mode=4`` write and bounded packet
  capture in a ``try/finally`` block (plus ``SIGINT``/``SIGTERM`` handlers)
  that restores ``con_mode=0``, brings the interface back up, and verifies
  ``con_mode`` reads ``0``.
- ZERO-MOCK: never fabricates frame counts or driver responses. Emits explicit
  ``STANDBY`` when opt-in is disabled, dry-run is active, lock is contended,
  or ``con_mode`` sysfs node is absent.
- OFFLINE-FIRST: Python 3 standard library only, zero external network calls.
- SELF-HEALING: refuses symlinked paths and uses atomic report writes.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_PRIMA_MODULE_NAME,
        DEFAULT_PROC_MODULES,
        DEFAULT_STOCK_WLAN_KO_PATHS,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CON_MODE_MISSING,
        REASON_DRY_RUN,
        REASON_MODULE_KO_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_STOCK_MODULE_KO_MISSING,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.prima_con_mode import (
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        detect_wireless_tcp_adb as _detect_wireless_tcp_adb,
        parse_adb_usb_devices as _parse_adb_usb_devices,
        read_con_mode,
        read_text_no_symlink as _read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
        write_text_no_symlink as _write_text_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
    )
    from deck.lab.validation import (
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_PRIMA_MODULE_NAME,
        DEFAULT_PROC_MODULES,
        DEFAULT_STOCK_WLAN_KO_PATHS,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CON_MODE_MISSING,
        REASON_DRY_RUN,
        REASON_MODULE_KO_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_STOCK_MODULE_KO_MISSING,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.prima_con_mode import (
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        detect_wireless_tcp_adb as _detect_wireless_tcp_adb,
        parse_adb_usb_devices as _parse_adb_usb_devices,
        read_con_mode,
        read_text_no_symlink as _read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
        write_text_no_symlink as _write_text_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
    )
    from deck.lab.validation import (
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_positive_float,
    )

PROBE_NAME = "prima_monitor_probe"
DEFAULT_DURATION_S = 5.0
MIN_DURATION_S = 0.1
MAX_DURATION_S = 30.0
DEFAULT_MAX_FRAMES = 64
MONITOR_CON_MODE = 4
STA_CON_MODE = 0
ETH_P_ALL = 0x0003
ARPHRD_ETHER = 1
ARPHRD_IEEE80211_RADIOTAP = 803
MIN_80211_PAYLOAD_BYTES = 10
DEFAULT_SYS_NET_ROOT = Path("/sys/class/net")
DEFAULT_MONITOR_SETTLE_TIMEOUT_S = 2.0
DEFAULT_MONITOR_SETTLE_POLL_S = 0.05
DEFAULT_TCPDUMP_SIGINT_GRACE_S = 1.0

_TCPDUMP_CAPTURED_RE = re.compile(r"(\d+)\s+packets?\s+captured", re.IGNORECASE)
_MODULE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DMESG_OOPS_RE = re.compile(
    r"(?:\bOops\b|BUG:|Kernel panic|Unable to handle kernel|Call Trace:|Internal error:|segfault at)",
    re.IGNORECASE,
)

PRIMA_MONITOR_UNVERIFIED_ASSUMPTIONS: Tuple[str, ...] = (
    *UNVERIFIED_HARDWARE_ASSUMPTIONS,
    "Whether the stock TB-X704V WCN3660B/prima 3.18.140 firmware accepts "
    "con_mode=4 and emits 802.11 radiotap frames without kernel rebuild.",
)

WhichFn = Callable[[str], Optional[str]]
CaptureFn = Callable[[str, float, int], Tuple[Optional[int], Optional[str]]]


class _ProbeInterrupted(BaseException):
    """Internal exception raised by SIGINT/SIGTERM handlers to trigger finally cleanup."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"Interrupted by signal {signum}")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Optional[str]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    parent = os.path.dirname(os.path.abspath(p_str))
    fd: Optional[int] = None
    tmp_path: Optional[str] = None
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".prima_probe_tmp_", dir=parent)
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p_str)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def detect_capture_tools(
    *,
    which_fn: WhichFn = shutil.which,
) -> Dict[str, Any]:
    """Detect available 802.11 radiotap capture mechanisms (read-only)."""
    tcpdump_path = which_fn("tcpdump")
    af_packet_supported = hasattr(socket, "AF_PACKET")
    if tcpdump_path:
        preferred: Optional[str] = "tcpdump"
    elif af_packet_supported:
        preferred = "af_packet"
    else:
        preferred = None

    return {
        "tcpdump_available": bool(tcpdump_path),
        "tcpdump_path": tcpdump_path,
        "af_packet_supported": af_packet_supported,
        "preferred": preferred,
    }


def _parse_tcpdump_frame_count(stdout: str, stderr: str) -> Optional[int]:
    match = _TCPDUMP_CAPTURED_RE.search(stderr) or _TCPDUMP_CAPTURED_RE.search(stdout)
    if match:
        return int(match.group(1))
    return None


def _run_tcpdump_with_graceful_sigint(
    cmd: Sequence[str],
    timeout_s: float,
    *,
    sigint_grace_s: float = DEFAULT_TCPDUMP_SIGINT_GRACE_S,
) -> CommandResult:
    """Run ``tcpdump`` with ``SIGINT`` before ``SIGKILL`` on timeout so stderr summary flushes."""
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        return CommandResult(returncode=127, stdout="", stderr=f"NOT_FOUND:{cmd[0]}")
    except OSError as exc:
        return CommandResult(returncode=126, stdout="", stderr=f"OS_ERROR:{exc.errno}:{exc}")

    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return CommandResult(
                returncode=proc.returncode if proc.returncode is not None else 0,
                stdout=stdout or "",
                stderr=stderr or "",
                timed_out=False,
            )
        except subprocess.TimeoutExpired:
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=max(0.0, float(sigint_grace_s)))
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                stdout, stderr = proc.communicate()
            return CommandResult(
                returncode=proc.returncode if proc.returncode is not None else 124,
                stdout=stdout or "",
                stderr=stderr or "",
                timed_out=True,
            )
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _capture_with_tcpdump(
    interface: str,
    duration_s: float,
    max_frames: int,
    *,
    tcpdump_path: str,
    command_runner: CommandRunner,
    sys_net_root: Path = DEFAULT_SYS_NET_ROOT,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
    sigint_grace_s: float = DEFAULT_TCPDUMP_SIGINT_GRACE_S,
) -> Tuple[Optional[int], Optional[str]]:
    validated_interface = validate_interface_name(interface)
    validated_max_frames = require_int(max_frames, "max_frames", min_value=1, clamp=False)
    iface_type_path = sysfs_iface_type_path(sys_net_root, validated_interface)
    settle_err = _wait_for_radiotap_iface(
        iface_type_path,
        settle_timeout_s=settle_timeout_s,
        settle_poll_s=settle_poll_s,
        error_prefix="TCPDUMP",
    )
    if settle_err is not None:
        return None, settle_err

    cmd = [
        tcpdump_path,
        "-i",
        validated_interface,
        "-y",
        "IEEE802_11_RADIO",
        "-c",
        str(validated_max_frames),
        "-nn",
        "-e",
        "-l",
    ]
    if command_runner is default_command_runner:
        res = _run_tcpdump_with_graceful_sigint(
            cmd,
            duration_s,
            sigint_grace_s=sigint_grace_s,
        )
    else:
        res = command_runner(cmd, duration_s)
    if res.timed_out:
        frames = _parse_tcpdump_frame_count(res.stdout, res.stderr)
        if frames is None:
            return None, "TCPDUMP_TIMEOUT_NO_SUMMARY"
        return frames, None
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip().splitlines()
        msg = detail[0] if detail else f"rc={res.returncode}"
        return None, f"TCPDUMP_ERROR:{res.returncode}:{msg}"
    frames = _parse_tcpdump_frame_count(res.stdout, res.stderr)
    if frames is None:
        return None, "TCPDUMP_SUMMARY_MISSING"
    return frames, None


def _is_plausible_radiotap_frame(packet: bytes) -> bool:
    """Validate IEEE 802.11 radiotap header, extended presence chain, and payload size."""
    if len(packet) < 8 + MIN_80211_PAYLOAD_BYTES:
        return False
    it_version, it_pad, it_len = struct.unpack_from("<BBH", packet, 0)
    if it_version != 0 or it_pad != 0:
        return False
    if it_len < 8 or it_len > len(packet):
        return False
    if len(packet) - it_len < MIN_80211_PAYLOAD_BYTES:
        return False

    offset = 4
    while True:
        if offset + 4 > it_len:
            return False
        (present,) = struct.unpack_from("<I", packet, offset)
        offset += 4
        if not (present & 0x80000000):
            break
    return True


def _wait_for_iface_type(
    iface_type_path: Path,
    expected_type: int,
    *,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
    error_prefix: str = "AF_PACKET",
    mismatch_code: str = "IFACE_TYPE_MISMATCH",
    allow_unobserved_missing: bool = False,
) -> Optional[str]:
    """Poll ``iface_type_path`` until it reports ``expected_type`` or times out.

    Fails closed immediately on symlink or non-transient OS errors, while
    retrying transient missing/driver-transition states until ``settle_timeout_s``.
    When ``allow_unobserved_missing`` is ``True`` and the type file is never
    observed (remaining missing or returning transient ``ENOENT``/``ENODEV``/``EAGAIN``
    errors throughout the settle window), returns ``None`` at timeout for offline
    test harness compatibility.
    """
    deadline = time.monotonic() + max(0.0, float(settle_timeout_s))
    poll_s = max(0.001, float(settle_poll_s))
    last_error: str = f"{error_prefix}_IFACE_TYPE_ERROR:UNOBSERVED:{iface_type_path}"
    saw_iface_type = False
    last_transient_missing = False

    while True:
        type_raw, type_err = _read_text_no_symlink(iface_type_path)
        if type_err is not None:
            if type_err.startswith("UNSAFE_SYMLINK:"):
                return f"{error_prefix}_IFACE_TYPE_ERROR:{type_err}"
            if type_err.startswith("MISSING_FILE:"):
                last_error = f"{error_prefix}_IFACE_TYPE_ERROR:{type_err}"
                last_transient_missing = True
            else:
                err_no: Optional[int] = None
                for prefix in ("OPEN_ERROR:", "READ_ERROR:"):
                    if type_err.startswith(prefix):
                        try:
                            err_no = int(type_err[len(prefix) :].split(":", 1)[0])
                        except ValueError:
                            err_no = None
                        break
                if err_no in (errno.ENOENT, errno.ENODEV, errno.EAGAIN):
                    last_error = f"{error_prefix}_IFACE_TYPE_ERROR:{type_err}"
                    last_transient_missing = True
                else:
                    return f"{error_prefix}_IFACE_TYPE_ERROR:{type_err}"
        elif type_raw is None:
            last_error = f"{error_prefix}_IFACE_TYPE_ERROR:{type_err}"
            last_transient_missing = False
        else:
            saw_iface_type = True
            last_transient_missing = False
            try:
                iface_type = int(type_raw.strip(), 0)
            except ValueError:
                last_error = f"{error_prefix}_IFACE_TYPE_INVALID:{type_raw.strip()!r}"
            else:
                if iface_type == expected_type:
                    return None
                last_error = (
                    f"{error_prefix}_{mismatch_code}:type={iface_type}:expected={expected_type}"
                )

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            if allow_unobserved_missing and not saw_iface_type and last_transient_missing:
                return None
            return last_error
        time.sleep(min(poll_s, remaining))


def _wait_for_radiotap_iface(
    iface_type_path: Path,
    *,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
    error_prefix: str = "AF_PACKET",
) -> Optional[str]:
    """Poll ``iface_type_path`` until it reports radiotap (803) or times out."""
    return _wait_for_iface_type(
        iface_type_path,
        ARPHRD_IEEE80211_RADIOTAP,
        settle_timeout_s=settle_timeout_s,
        settle_poll_s=settle_poll_s,
        error_prefix=error_prefix,
        mismatch_code="NOT_RADIOTAP",
    )


def _capture_with_af_packet(
    interface: str,
    duration_s: float,
    max_frames: int,
    *,
    sys_net_root: Path = DEFAULT_SYS_NET_ROOT,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
) -> Tuple[Optional[int], Optional[str]]:
    validated_interface = validate_interface_name(interface)
    validated_max_frames = require_int(max_frames, "max_frames", min_value=1, clamp=False)
    if not hasattr(socket, "AF_PACKET"):
        return None, "AF_PACKET_UNSUPPORTED"

    iface_type_path = sysfs_iface_type_path(sys_net_root, validated_interface)
    settle_err = _wait_for_radiotap_iface(
        iface_type_path,
        settle_timeout_s=settle_timeout_s,
        settle_poll_s=settle_poll_s,
    )
    if settle_err is not None:
        return None, settle_err

    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        sock.bind((validated_interface, 0))
        sock.setblocking(False)
        deadline = time.monotonic() + duration_s
        observed = 0
        while observed < validated_max_frames:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                readable, _, _ = select.select([sock], [], [], min(remaining, 0.25))
            except InterruptedError:
                continue
            if not readable:
                continue
            try:
                pkt, addr = sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                continue
            if not pkt:
                continue
            if (
                not isinstance(addr, (tuple, list))
                or len(addr) < 4
                or addr[3] != ARPHRD_IEEE80211_RADIOTAP
            ):
                continue
            if _is_plausible_radiotap_frame(pkt):
                observed += 1
        return observed, None
    except OSError as exc:
        return None, f"AF_PACKET_ERROR:{exc.errno}:{exc}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def validate_module_name(name: Any) -> str:
    """Validate a Linux kernel module name against option/path injection."""
    if not isinstance(name, str) or not _MODULE_NAME_RE.match(name):
        raise ValueError(f"Invalid module_name: {name!r}")
    return name


def _parse_proc_modules(raw: str) -> List[str]:
    loaded: List[str] = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if parts:
            loaded.append(parts[0])
    return loaded


def _inspect_ko_modinfo(
    ko_path: Path,
    expected_vermagic: str,
    command_runner: CommandRunner,
) -> Dict[str, Any]:
    """Inspect a candidate ``.ko`` via ``modinfo`` (if installed) to verify vermagic."""
    res = command_runner(["modinfo", os.fspath(ko_path)], 5.0)
    if res.returncode == 127:
        return {
            "available": False,
            "checked": False,
            "vermagic": None,
            "release": None,
            "vermagic_match": None,
            "modversions": None,
            "mod_unload": None,
            "error": None,
        }
    if res.timed_out:
        return {
            "available": True,
            "checked": True,
            "vermagic": None,
            "release": None,
            "vermagic_match": False,
            "modversions": None,
            "mod_unload": None,
            "error": "MODINFO_TIMEOUT",
        }
    if res.returncode != 0:
        return {
            "available": True,
            "checked": True,
            "vermagic": None,
            "release": None,
            "vermagic_match": False,
            "modversions": None,
            "mod_unload": None,
            "error": f"MODINFO_ERROR:rc={res.returncode}",
        }

    vermagic = ""
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if line.lower().startswith("vermagic:"):
            vermagic = line.split(":", 1)[1].strip()
            break
    if not vermagic:
        return {
            "available": True,
            "checked": True,
            "vermagic": None,
            "release": None,
            "vermagic_match": False,
            "modversions": False,
            "mod_unload": False,
            "error": "MODINFO_VERMAGIC_MISSING",
        }

    tokens = vermagic.split()
    release = tokens[0] if tokens else ""
    vermagic_match = release == expected_vermagic
    has_modversions = "modversions" in tokens
    has_mod_unload = "mod_unload" in tokens
    err: Optional[str] = None
    if not vermagic_match:
        err = f"MODULE_VERMAGIC_MISMATCH:got={release}:expected={expected_vermagic}"
    return {
        "available": True,
        "checked": True,
        "vermagic": vermagic,
        "release": release,
        "vermagic_match": vermagic_match,
        "modversions": has_modversions,
        "mod_unload": has_mod_unload,
        "error": err,
    }


def _resolve_stock_module_ko(
    stock_module_ko: Optional[Path],
    default_paths: Sequence[str] = DEFAULT_STOCK_WLAN_KO_PATHS,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve and validate the stock ``wlan.ko`` path used for automatic rollback."""
    if stock_module_ko is not None:
        p_str = os.fspath(stock_module_ko)
        if os.path.islink(p_str):
            return None, f"UNSAFE_SYMLINK:{p_str}"
        if not os.path.exists(p_str):
            return None, f"MISSING_FILE:{p_str}"
        if not os.path.isfile(p_str):
            return None, f"NOT_REGULAR_FILE:{p_str}"
        return stock_module_ko, None

    for candidate_str in default_paths:
        if os.path.islink(candidate_str):
            continue
        if os.path.isfile(candidate_str):
            return Path(candidate_str), None
    return None, REASON_STOCK_MODULE_KO_MISSING


def _capture_dmesg_lines(command_runner: CommandRunner) -> Tuple[Optional[List[str]], Optional[str]]:
    res = command_runner(["dmesg"], 5.0)
    if res.timed_out:
        return None, "DMESG_TIMEOUT"
    if res.returncode != 0:
        return None, f"DMESG_UNAVAILABLE:rc={res.returncode}"
    return res.stdout.splitlines(), None


def _detect_dmesg_oops(
    before_lines: Optional[List[str]],
    after_lines: Optional[List[str]],
) -> List[str]:
    """Return any newly appended kernel log lines matching oops/panic/BUG patterns."""
    if after_lines is None:
        return []
    if before_lines is None:
        delta = after_lines
    elif len(after_lines) >= len(before_lines) and after_lines[: len(before_lines)] == before_lines:
        delta = after_lines[len(before_lines) :]
    else:
        before_set = set(before_lines)
        delta = [line for line in after_lines if line not in before_set]
    return [line.strip() for line in delta if _DMESG_OOPS_RE.search(line)]


def _wait_for_con_mode_ready(
    con_mode_path: Path,
    *,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
) -> Tuple[Optional[int], Optional[str]]:
    """Poll ``con_mode_path`` until readable after ``insmod``, or time out."""
    deadline = time.monotonic() + max(0.0, float(settle_timeout_s))
    poll_s = max(0.001, float(settle_poll_s))
    last_err: Optional[str] = f"MISSING_FILE:{con_mode_path}"

    while True:
        val, err = read_con_mode(con_mode_path)
        if err is None:
            return val, None
        if err.startswith("UNSAFE_SYMLINK:"):
            return None, err
        last_err = err
        transient = err.startswith("MISSING_FILE:")
        if not transient:
            for prefix in ("OPEN_ERROR:", "READ_ERROR:"):
                if err.startswith(prefix):
                    try:
                        err_no = int(err[len(prefix) :].split(":", 1)[0])
                    except ValueError:
                        err_no = None
                    if err_no in (errno.ENOENT, errno.ENODEV, errno.EAGAIN):
                        transient = True
                    break
        if not transient:
            return None, err
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return None, last_err
        time.sleep(min(poll_s, remaining))


def _clamp_duration(duration_s: float) -> float:
    valid_duration = require_positive_float(duration_s, "duration_s")
    return require_bounded_float(
        valid_duration,
        "duration_s",
        min_value=MIN_DURATION_S,
        max_value=MAX_DURATION_S,
        clamp=True,
    )


def _base_report(
    *,
    timestamp: str,
    status: str,
    reason: str,
    execute: bool,
    interface: str,
    duration_s: float,
    con_mode_path: Path,
    con_mode_before: Optional[int] = None,
    con_mode_during: Optional[int] = None,
    con_mode_after: Optional[int] = None,
    radiotap_frames_observed: Optional[int] = None,
    wifi_recovered: Optional[bool] = None,
    preflight: Optional[Dict[str, Any]] = None,
    failures: Optional[List[str]] = None,
    lock: Optional[Dict[str, Any]] = None,
    module_swap: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "timestamp_utc": timestamp,
        "module": LAB_MODULE_NAME,
        "probe": PROBE_NAME,
        "status": status,
        "reason": reason,
        "opt_in_env": ENV_OPT_IN,
        "execute": execute,
        "interface": interface,
        "duration_s": duration_s,
        "con_mode_path": os.fspath(con_mode_path),
        "con_mode_before": con_mode_before,
        "con_mode_during": con_mode_during,
        "con_mode_after": con_mode_after,
        "radiotap_frames_observed": radiotap_frames_observed,
        "wifi_recovered": wifi_recovered,
        "failures": list(failures) if failures is not None else [],
        "unverified_hardware_assumptions": list(PRIMA_MONITOR_UNVERIFIED_ASSUMPTIONS),
    }
    if preflight is not None:
        report["preflight"] = preflight
    if lock is not None:
        report["lock"] = lock
    if module_swap is not None:
        report["module_swap"] = module_swap
    return report


def run_probe(
    *,
    env: Optional[Mapping[str, str]] = None,
    execute: bool = False,
    duration_s: float = DEFAULT_DURATION_S,
    max_frames: int = DEFAULT_MAX_FRAMES,
    interface: str = DEFAULT_WIFI_INTERFACE,
    con_mode_path: Path = Path(DEFAULT_CON_MODE_PATH),
    usb_state_path: Path = Path(DEFAULT_USB_STATE_PATH),
    usb_functions_path: Path = Path(DEFAULT_USB_FUNCTIONS_PATH),
    sys_net_root: Path = DEFAULT_SYS_NET_ROOT,
    settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
    command_runner: CommandRunner = default_command_runner,
    which_fn: WhichFn = shutil.which,
    capture_fn: Optional[CaptureFn] = None,
    lock_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
    history_path: Optional[Path] = None,
    max_history_bytes: int = 2 * 1024 * 1024,
    module_ko: Optional[Path] = None,
    stock_module_ko: Optional[Path] = None,
    module_name: str = DEFAULT_PRIMA_MODULE_NAME,
    proc_modules_path: Path = Path(DEFAULT_PROC_MODULES),
    expected_vermagic: str = EXPECTED_KERNEL_RELEASE,
    stock_module_search_paths: Sequence[str] = DEFAULT_STOCK_WLAN_KO_PATHS,
) -> Dict[str, Any]:
    """Run the opt-in ADB-safe prima ``con_mode=4`` (Stage 1) or ``.ko`` swap (Stage 2) probe."""
    timestamp = _utc_now_iso()
    source_env = os.environ if env is None else env
    validated_interface = validate_interface_name(interface)
    validated_module_name = validate_module_name(module_name)
    bounded_duration = _clamp_duration(duration_s)
    validated_max_frames = require_int(max_frames, "max_frames", min_value=1, clamp=False)
    interface = validated_interface
    module_name = validated_module_name
    stage2_enabled = module_ko is not None

    if not is_opt_in_enabled(source_env):
        return _base_report(
            timestamp=timestamp,
            status=STATE_STANDBY,
            reason=REASON_OPT_IN_DISABLED,
            execute=execute,
            interface=interface,
            duration_s=bounded_duration,
            con_mode_path=con_mode_path,
        )

    resolved_lock = (
        lock_path
        if lock_path is not None
        else default_con_mode_lockfile(env=source_env)
    )
    resolved_report = (
        report_path
        if report_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, f"latest_{PROBE_NAME}.json", env=source_env)
    )
    resolved_history = (
        history_path
        if history_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, f"{PROBE_NAME}_history.jsonl", env=source_env)
    )

    lock = LabInstanceLock(resolved_lock)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return _base_report(
            timestamp=timestamp,
            status=STATE_STANDBY,
            reason=lock_res.reason,
            execute=execute,
            interface=interface,
            duration_s=bounded_duration,
            con_mode_path=con_mode_path,
            lock=lock_res.to_dict(),
        )

    try:
        # Fail closed on symlinks for any inspected or written path
        symlink_candidates: List[Path] = [
            con_mode_path,
            usb_state_path,
            usb_functions_path,
            resolved_report,
        ]
        if stage2_enabled:
            assert module_ko is not None
            symlink_candidates.extend([module_ko, proc_modules_path])
            if stock_module_ko is not None:
                symlink_candidates.append(stock_module_ko)

        for candidate in symlink_candidates:
            if os.path.islink(os.fspath(candidate)):
                return _base_report(
                    timestamp=timestamp,
                    status=STATE_STANDBY,
                    reason=REASON_UNSAFE_SYMLINK,
                    execute=execute,
                    interface=interface,
                    duration_s=bounded_duration,
                    con_mode_path=con_mode_path,
                    failures=[f"UNSAFE_SYMLINK:{candidate}"],
                    lock=lock_res.to_dict(),
                )

        # Read-only preflight checks
        con_mode_before, read_err = read_con_mode(con_mode_path)
        con_mode_exists = read_err is None or not read_err.startswith("MISSING_FILE:")
        transport = check_transport_safety(
            env=source_env,
            usb_state_path=usb_state_path,
            usb_functions_path=usb_functions_path,
            command_runner=command_runner,
        )
        capture_tools = detect_capture_tools(which_fn=which_fn)

        preflight: Dict[str, Any] = {
            "con_mode_exists": con_mode_exists,
            "con_mode_read_error": read_err,
            "transport": transport,
            "capture_tools": capture_tools,
        }

        def _persist(rep: Dict[str, Any]) -> Dict[str, Any]:
            write_err = _atomic_write_json(resolved_report, rep)
            if write_err is not None:
                rep["report_write_error"] = write_err
            writer = RotatingJsonlWriter(
                resolved_history,
                max_total_bytes=max_history_bytes,
                backup_count=2,
            )
            history_entry: Dict[str, Any] = {
                "timestamp_utc": timestamp,
                "status": rep["status"],
                "reason": rep["reason"],
                "execute": execute,
                "con_mode_before": rep["con_mode_before"],
                "con_mode_during": rep["con_mode_during"],
                "con_mode_after": rep["con_mode_after"],
                "radiotap_frames_observed": rep["radiotap_frames_observed"],
                "wifi_recovered": rep["wifi_recovered"],
                "failures": rep["failures"],
            }
            if "module_swap" in rep:
                history_entry["module_swap"] = {
                    "module_name": rep["module_swap"].get("module_name"),
                    "test_module_ko": rep["module_swap"].get("test_module_ko"),
                    "dmesg_oops_detected": rep["module_swap"].get("dmesg_oops_detected"),
                    "rollback_ok": rep["module_swap"].get("rollback_ok"),
                }
            writer.append(history_entry)
            return rep

        # Stage 2 (--module-ko) preflight: verify /proc/modules, candidate .ko, modinfo, stock .ko
        was_originally_loaded = False
        resolved_stock_ko: Optional[Path] = None
        stock_ko_err: Optional[str] = None
        modinfo_info: Optional[Dict[str, Any]] = None
        stage2_preflight: Optional[Dict[str, Any]] = None

        if stage2_enabled:
            assert module_ko is not None
            proc_raw, proc_err = _read_text_no_symlink(proc_modules_path)
            if proc_err is not None:
                if proc_err.startswith("MISSING_FILE:"):
                    preflight["module_swap"] = {
                        "proc_modules_present": False,
                        "proc_modules_path": os.fspath(proc_modules_path),
                        "test_module_ko": os.fspath(module_ko),
                    }
                    return _persist(
                        _base_report(
                            timestamp=timestamp,
                            status=STATE_STANDBY,
                            reason=REASON_PROC_MODULES_MISSING,
                            execute=execute,
                            interface=interface,
                            duration_s=bounded_duration,
                            con_mode_path=con_mode_path,
                            con_mode_before=con_mode_before,
                            preflight=preflight,
                            lock=lock_res.to_dict(),
                        )
                    )
                err_code = f"PROC_MODULES_READ_ERROR:{proc_err}"
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_FAIL,
                        reason=err_code,
                        execute=execute,
                        interface=interface,
                        duration_s=bounded_duration,
                        con_mode_path=con_mode_path,
                        con_mode_before=con_mode_before,
                        preflight=preflight,
                        failures=[err_code],
                        lock=lock_res.to_dict(),
                    )
                )

            loaded_modules = _parse_proc_modules(proc_raw or "")
            was_originally_loaded = module_name in loaded_modules

            ko_str = os.fspath(module_ko)
            if not os.path.exists(ko_str):
                preflight["module_swap"] = {
                    "proc_modules_present": True,
                    "module_name": module_name,
                    "was_originally_loaded": was_originally_loaded,
                    "test_module_ko": ko_str,
                    "test_module_exists": False,
                }
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_STANDBY,
                        reason=REASON_MODULE_KO_MISSING,
                        execute=execute,
                        interface=interface,
                        duration_s=bounded_duration,
                        con_mode_path=con_mode_path,
                        con_mode_before=con_mode_before,
                        preflight=preflight,
                        lock=lock_res.to_dict(),
                    )
                )
            if not os.path.isfile(ko_str):
                err_code = f"NOT_REGULAR_FILE:{ko_str}"
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_FAIL,
                        reason=err_code,
                        execute=execute,
                        interface=interface,
                        duration_s=bounded_duration,
                        con_mode_path=con_mode_path,
                        con_mode_before=con_mode_before,
                        preflight=preflight,
                        failures=[err_code],
                        lock=lock_res.to_dict(),
                    )
                )

            modinfo_info = _inspect_ko_modinfo(module_ko, expected_vermagic, command_runner)
            resolved_stock_ko, stock_ko_err = _resolve_stock_module_ko(
                stock_module_ko,
                default_paths=stock_module_search_paths,
            )
            stage2_preflight = {
                "proc_modules_present": True,
                "proc_modules_path": os.fspath(proc_modules_path),
                "module_name": module_name,
                "was_originally_loaded": was_originally_loaded,
                "test_module_ko": ko_str,
                "test_module_exists": True,
                "stock_module_ko": os.fspath(resolved_stock_ko) if resolved_stock_ko else None,
                "stock_module_error": stock_ko_err,
                "expected_vermagic": expected_vermagic,
                "modinfo": modinfo_info,
            }
            preflight["module_swap"] = stage2_preflight

        if not stage2_enabled and not con_mode_exists:
            return _persist(
                _base_report(
                    timestamp=timestamp,
                    status=STATE_STANDBY,
                    reason=REASON_CON_MODE_MISSING,
                    execute=execute,
                    interface=interface,
                    duration_s=bounded_duration,
                    con_mode_path=con_mode_path,
                    con_mode_before=None,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                )
            )

        if not execute:
            return _persist(
                _base_report(
                    timestamp=timestamp,
                    status=STATE_STANDBY,
                    reason=REASON_DRY_RUN,
                    execute=False,
                    interface=interface,
                    duration_s=bounded_duration,
                    con_mode_path=con_mode_path,
                    con_mode_before=con_mode_before,
                    con_mode_after=con_mode_before,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                )
            )

        # --execute requires verified USB ADB transport (never Wi-Fi SSH)
        if not transport["safe"]:
            refusal_reason = str(transport["reason"])
            return _persist(
                _base_report(
                    timestamp=timestamp,
                    status=STATE_FAIL,
                    reason=refusal_reason,
                    execute=True,
                    interface=interface,
                    duration_s=bounded_duration,
                    con_mode_path=con_mode_path,
                    con_mode_before=con_mode_before,
                    con_mode_during=None,
                    con_mode_after=con_mode_before,
                    radiotap_frames_observed=None,
                    wifi_recovered=None,
                    preflight=preflight,
                    failures=[refusal_reason],
                    lock=lock_res.to_dict(),
                )
            )

        # Stage 2 pre-swap fail-closed guards (before touching rmmod/insmod)
        if stage2_enabled:
            assert module_ko is not None and modinfo_info is not None
            if modinfo_info["checked"] and not modinfo_info["vermagic_match"]:
                fail_reason = str(modinfo_info["error"] or "MODULE_VERMAGIC_MISMATCH")
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_FAIL,
                        reason=fail_reason,
                        execute=True,
                        interface=interface,
                        duration_s=bounded_duration,
                        con_mode_path=con_mode_path,
                        con_mode_before=con_mode_before,
                        con_mode_after=con_mode_before,
                        preflight=preflight,
                        failures=[fail_reason],
                        lock=lock_res.to_dict(),
                        module_swap={
                            "enabled": True,
                            "module_name": module_name,
                            "test_module_ko": os.fspath(module_ko),
                            "stock_module_ko": os.fspath(resolved_stock_ko) if resolved_stock_ko else None,
                            "was_originally_loaded": was_originally_loaded,
                            "test_module_loaded": False,
                            "dmesg_oops_detected": False,
                            "dmesg_oops_lines": [],
                            "rollback_attempted": False,
                            "rollback_ok": True,
                        },
                    )
                )
            if was_originally_loaded and resolved_stock_ko is None:
                fail_reason = str(stock_ko_err or REASON_STOCK_MODULE_KO_MISSING)
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_FAIL,
                        reason=fail_reason,
                        execute=True,
                        interface=interface,
                        duration_s=bounded_duration,
                        con_mode_path=con_mode_path,
                        con_mode_before=con_mode_before,
                        con_mode_after=con_mode_before,
                        preflight=preflight,
                        failures=[fail_reason],
                        lock=lock_res.to_dict(),
                        module_swap={
                            "enabled": True,
                            "module_name": module_name,
                            "test_module_ko": os.fspath(module_ko),
                            "stock_module_ko": None,
                            "was_originally_loaded": True,
                            "test_module_loaded": False,
                            "dmesg_oops_detected": False,
                            "dmesg_oops_lines": [],
                            "rollback_attempted": False,
                            "rollback_ok": True,
                        },
                    )
                )

        # Execute mode: toggle con_mode=4 (and swap .ko in Stage 2), capture, and ALWAYS restore
        failures: List[str] = []
        con_mode_during: Optional[int] = None
        con_mode_after: Optional[int] = None
        radiotap_frames_observed: Optional[int] = None
        wifi_recovered: bool = False

        stock_module_unloaded = False
        test_module_loaded = False
        dmesg_baseline: Optional[List[str]] = None
        dmesg_oops_lines: List[str] = []
        rollback_attempted = False
        rollback_ok: Optional[bool] = None

        if stage2_enabled:
            dmesg_baseline, _ = _capture_dmesg_lines(command_runner)

        in_main_thread = threading.current_thread() is threading.main_thread()
        prev_sigint = None
        prev_sigterm = None

        def _handle_signal(signum: int, _frame: Any) -> None:
            raise _ProbeInterrupted(signum)

        if in_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        iface_type_path = sysfs_iface_type_path(sys_net_root, interface)

        try:
            proceed_to_con_mode = True

            if stage2_enabled:
                assert module_ko is not None
                if was_originally_loaded:
                    command_runner(["ip", "link", "set", "dev", interface, "down"], 5.0)
                    rm_res = command_runner(["rmmod", module_name], 10.0)
                    if rm_res.timed_out or rm_res.returncode != 0:
                        failures.append(f"RMMOD_STOCK_FAILED:rc={rm_res.returncode}")
                        proceed_to_con_mode = False
                    else:
                        stock_module_unloaded = True

                if proceed_to_con_mode:
                    ins_res = command_runner(["insmod", os.fspath(module_ko)], 10.0)
                    if ins_res.timed_out or ins_res.returncode != 0:
                        failures.append(f"INSMOD_TEST_FAILED:rc={ins_res.returncode}")
                        proceed_to_con_mode = False
                    else:
                        test_module_loaded = True

                if proceed_to_con_mode:
                    dmesg_after_ins, _ = _capture_dmesg_lines(command_runner)
                    oops_hits = _detect_dmesg_oops(dmesg_baseline, dmesg_after_ins)
                    if oops_hits:
                        dmesg_oops_lines.extend(oops_hits)
                        failures.append("DMESG_OOPS_DETECTED")
                        proceed_to_con_mode = False

                if proceed_to_con_mode:
                    _, init_err = _wait_for_con_mode_ready(
                        con_mode_path,
                        settle_timeout_s=settle_timeout_s,
                        settle_poll_s=settle_poll_s,
                    )
                    if init_err is not None:
                        failures.append(f"MODULE_INIT_FAILED:{init_err}")
                        proceed_to_con_mode = False

            if proceed_to_con_mode:
                write_err = write_con_mode(con_mode_path, MONITOR_CON_MODE)
                if write_err is not None:
                    failures.append(f"CON_MODE_SET_WRITE_ERROR:{write_err}")
                else:
                    con_mode_during, during_err = read_con_mode(con_mode_path)
                    if during_err is not None:
                        failures.append(f"CON_MODE_READBACK_ERROR:{during_err}")
                    elif con_mode_during != MONITOR_CON_MODE:
                        failures.append(f"CON_MODE_SET_FAILED:got={con_mode_during}")
                    else:
                        settle_err: Optional[str] = None
                        if capture_fn is None:
                            settle_err = _wait_for_radiotap_iface(
                                iface_type_path,
                                settle_timeout_s=settle_timeout_s,
                                settle_poll_s=settle_poll_s,
                            )
                        if settle_err is not None:
                            failures.append(f"MONITOR_SETTLE_FAILED:{settle_err}")
                        else:
                            up_ok, up_err = bring_interface_up(
                                interface,
                                command_runner=command_runner,
                                retry_timeout_s=settle_timeout_s,
                                retry_poll_s=settle_poll_s,
                            )
                            if not up_ok:
                                failures.append(f"IFACE_UP_MONITOR_FAILED:{up_err}")
                            else:
                                if capture_fn is not None:
                                    frames, cap_err = capture_fn(
                                        interface, bounded_duration, validated_max_frames
                                    )
                                elif capture_tools["tcpdump_available"] and capture_tools["tcpdump_path"]:
                                    frames, cap_err = _capture_with_tcpdump(
                                        interface,
                                        bounded_duration,
                                        validated_max_frames,
                                        tcpdump_path=capture_tools["tcpdump_path"],
                                        command_runner=command_runner,
                                        sys_net_root=sys_net_root,
                                        settle_timeout_s=settle_timeout_s,
                                        settle_poll_s=settle_poll_s,
                                    )
                                elif capture_tools["af_packet_supported"]:
                                    frames, cap_err = _capture_with_af_packet(
                                        interface,
                                        bounded_duration,
                                        validated_max_frames,
                                        sys_net_root=sys_net_root,
                                        settle_timeout_s=settle_timeout_s,
                                        settle_poll_s=settle_poll_s,
                                    )
                                else:
                                    frames, cap_err = None, "NO_CAPTURE_TOOL_AVAILABLE"
                                radiotap_frames_observed = frames
                                if cap_err is not None:
                                    failures.append(f"CAPTURE_ERROR:{cap_err}")
                                elif frames is None or frames <= 0:
                                    failures.append("NO_RADIOTAP_FRAMES_OBSERVED")

                if stage2_enabled:
                    dmesg_post_cap, _ = _capture_dmesg_lines(command_runner)
                    post_oops = _detect_dmesg_oops(dmesg_baseline, dmesg_post_cap)
                    new_oops = [line for line in post_oops if line not in dmesg_oops_lines]
                    if new_oops:
                        dmesg_oops_lines.extend(new_oops)
                        if "DMESG_OOPS_DETECTED" not in failures:
                            failures.append("DMESG_OOPS_DETECTED")
        except _ProbeInterrupted as exc:
            failures.append(f"SIGNAL_INTERRUPTED:{exc.signum}")
        except Exception as exc:  # noqa: BLE001 - must always restore con_mode=0 / stock module
            failures.append(f"CAPTURE_EXCEPTION:{type(exc).__name__}:{exc}")
        finally:
            if in_main_thread:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                if stage2_enabled:
                    # Best-effort con_mode=0 before unloading test module
                    if os.path.exists(os.fspath(con_mode_path)):
                        write_con_mode(con_mode_path, STA_CON_MODE)

                    rollback_errors: List[str] = []
                    if test_module_loaded:
                        rollback_attempted = True
                        command_runner(["ip", "link", "set", "dev", interface, "down"], 5.0)
                        rm_test = command_runner(["rmmod", module_name], 10.0)
                        if rm_test.timed_out or rm_test.returncode != 0:
                            err_msg = f"ROLLBACK_RMMOD_FAILED:rc={rm_test.returncode}"
                            rollback_errors.append(err_msg)
                            failures.append(err_msg)
                        else:
                            test_module_loaded = False

                    stock_reloaded = False
                    if was_originally_loaded and stock_module_unloaded:
                        rollback_attempted = True
                        if resolved_stock_ko is None:
                            err_msg = REASON_STOCK_MODULE_KO_MISSING
                            rollback_errors.append(err_msg)
                            failures.append(err_msg)
                        else:
                            ins_stock = command_runner(
                                ["insmod", os.fspath(resolved_stock_ko)], 10.0
                            )
                            if ins_stock.timed_out or ins_stock.returncode != 0:
                                err_msg = f"ROLLBACK_INSMOD_STOCK_FAILED:rc={ins_stock.returncode}"
                                rollback_errors.append(err_msg)
                                failures.append(err_msg)
                            else:
                                stock_reloaded = True

                    if was_originally_loaded and (stock_reloaded or not stock_module_unloaded):
                        _, ready_err = _wait_for_con_mode_ready(
                            con_mode_path,
                            settle_timeout_s=settle_timeout_s,
                            settle_poll_s=settle_poll_s,
                        )
                        restore_write_err: Optional[str] = None
                        if ready_err is None:
                            restore_write_err = write_con_mode(con_mode_path, STA_CON_MODE)
                            if restore_write_err is not None:
                                rollback_errors.append(
                                    f"RESTORE_CON_MODE_WRITE_ERROR:{restore_write_err}"
                                )
                                failures.append(
                                    f"RESTORE_CON_MODE_WRITE_ERROR:{restore_write_err}"
                                )
                        else:
                            rollback_errors.append(f"ROLLBACK_CON_MODE_MISSING:{ready_err}")
                            failures.append(f"ROLLBACK_CON_MODE_MISSING:{ready_err}")

                        restore_settle_err: Optional[str] = None
                        if capture_fn is None and ready_err is None:
                            restore_settle_err = _wait_for_iface_type(
                                iface_type_path,
                                ARPHRD_ETHER,
                                settle_timeout_s=settle_timeout_s,
                                settle_poll_s=settle_poll_s,
                                error_prefix="RESTORE",
                                allow_unobserved_missing=True,
                            )
                            if restore_settle_err is not None:
                                rollback_errors.append(restore_settle_err)
                                failures.append(restore_settle_err)

                        if ready_err is None and restore_settle_err is None:
                            restore_up_ok, restore_up_err = bring_interface_up(
                                interface,
                                command_runner=command_runner,
                                retry_timeout_s=settle_timeout_s,
                                retry_poll_s=settle_poll_s,
                            )
                            if not restore_up_ok:
                                rollback_errors.append(f"RESTORE_IFACE_UP_FAILED:{restore_up_err}")
                                failures.append(f"RESTORE_IFACE_UP_FAILED:{restore_up_err}")
                        else:
                            restore_up_ok = False

                        if ready_err is None:
                            con_mode_after, after_err = read_con_mode(con_mode_path)
                            if after_err is not None:
                                rollback_errors.append(
                                    f"RESTORE_CON_MODE_READBACK_ERROR:{after_err}"
                                )
                                failures.append(f"RESTORE_CON_MODE_READBACK_ERROR:{after_err}")
                            elif con_mode_after != STA_CON_MODE:
                                rollback_errors.append(
                                    f"RESTORE_CON_MODE_MISMATCH:got={con_mode_after}"
                                )
                                failures.append(f"RESTORE_CON_MODE_MISMATCH:got={con_mode_after}")

                        wifi_recovered = (
                            ready_err is None
                            and restore_write_err is None
                            and restore_settle_err is None
                            and con_mode_after == STA_CON_MODE
                            and restore_up_ok
                            and not rollback_errors
                        )
                        rollback_ok = not rollback_errors and wifi_recovered
                    else:
                        rollback_ok = not rollback_errors and not test_module_loaded
                        wifi_recovered = rollback_ok
                else:
                    restore_write_err = write_con_mode(con_mode_path, STA_CON_MODE)
                    if restore_write_err is not None:
                        failures.append(f"RESTORE_CON_MODE_WRITE_ERROR:{restore_write_err}")

                    restore_settle_err = None
                    if capture_fn is None:
                        restore_settle_err = _wait_for_iface_type(
                            iface_type_path,
                            ARPHRD_ETHER,
                            settle_timeout_s=settle_timeout_s,
                            settle_poll_s=settle_poll_s,
                            error_prefix="RESTORE",
                            allow_unobserved_missing=True,
                        )
                        if restore_settle_err is not None:
                            failures.append(restore_settle_err)

                    if restore_settle_err is None:
                        restore_up_ok, restore_up_err = bring_interface_up(
                            interface,
                            command_runner=command_runner,
                            retry_timeout_s=settle_timeout_s,
                            retry_poll_s=settle_poll_s,
                        )
                        if not restore_up_ok:
                            failures.append(f"RESTORE_IFACE_UP_FAILED:{restore_up_err}")
                    else:
                        restore_up_ok = False

                    con_mode_after, after_err = read_con_mode(con_mode_path)
                    if after_err is not None:
                        failures.append(f"RESTORE_CON_MODE_READBACK_ERROR:{after_err}")
                    elif con_mode_after != STA_CON_MODE:
                        failures.append(f"RESTORE_CON_MODE_MISMATCH:got={con_mode_after}")

                    wifi_recovered = (
                        restore_write_err is None
                        and restore_settle_err is None
                        and con_mode_after == STA_CON_MODE
                        and restore_up_ok
                    )
            finally:
                if in_main_thread:
                    if prev_sigint is not None:
                        signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigterm is not None:
                        signal.signal(signal.SIGTERM, prev_sigterm)

        status = STATE_FAIL if failures else STATE_PASS
        reason = failures[0] if failures else "OK"

        module_swap_report: Optional[Dict[str, Any]] = None
        if stage2_enabled:
            assert module_ko is not None
            module_swap_report = {
                "enabled": True,
                "module_name": module_name,
                "test_module_ko": os.fspath(module_ko),
                "stock_module_ko": os.fspath(resolved_stock_ko) if resolved_stock_ko else None,
                "was_originally_loaded": was_originally_loaded,
                "test_module_loaded": test_module_loaded,
                "dmesg_oops_detected": bool(dmesg_oops_lines),
                "dmesg_oops_lines": dmesg_oops_lines,
                "rollback_attempted": rollback_attempted,
                "rollback_ok": rollback_ok,
            }

        return _persist(
            _base_report(
                timestamp=timestamp,
                status=status,
                reason=reason,
                execute=True,
                interface=interface,
                duration_s=bounded_duration,
                con_mode_path=con_mode_path,
                con_mode_before=con_mode_before,
                con_mode_during=con_mode_during,
                con_mode_after=con_mode_after,
                radiotap_frames_observed=radiotap_frames_observed,
                wifi_recovered=wifi_recovered,
                preflight=preflight,
                failures=failures,
                lock=lock_res.to_dict(),
                module_swap=module_swap_report,
            )
        )
    finally:
        lock.release()


def _argparse_positive_int(raw: str) -> int:
    """argparse ``type=`` converter accepting only integers >= 1."""
    try:
        return require_int(raw, "max_frames", min_value=1, clamp=False)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _argparse_module_name(raw: str) -> str:
    """argparse ``type=`` converter enforcing ``validate_module_name``."""
    try:
        return validate_module_name(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "ADB-safe Stage 1 con_mode=4 and Stage 2 prima .ko swap monitor-mode probe "
            f"for TB-X704V prima 3.18.140. Requires {ENV_OPT_IN}=1 (and --execute to mutate)."
        )
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually toggle con_mode=4 (and swap --module-ko if provided), capture, and restore.",
    )
    parser.add_argument(
        "--module-ko",
        type=Path,
        default=None,
        help="Stage 2: path to candidate prima wlan.ko module to swap in via rmmod/insmod.",
    )
    parser.add_argument(
        "--stock-module-ko",
        type=Path,
        default=None,
        help="Stage 2: path to stock wlan.ko for automatic rollback (auto-detected if omitted).",
    )
    parser.add_argument(
        "--module-name",
        type=_argparse_module_name,
        default=DEFAULT_PRIMA_MODULE_NAME,
        help=f"Stage 2: kernel module name for rmmod (default: {DEFAULT_PRIMA_MODULE_NAME}).",
    )
    parser.add_argument(
        "--proc-modules-path",
        type=Path,
        default=Path(DEFAULT_PROC_MODULES),
        help=f"Stage 2: path to /proc/modules (default: {DEFAULT_PROC_MODULES}).",
    )
    parser.add_argument(
        "--expected-vermagic",
        default=EXPECTED_KERNEL_RELEASE,
        help=f"Stage 2: expected modinfo vermagic prefix (default: {EXPECTED_KERNEL_RELEASE}).",
    )
    parser.add_argument(
        "--duration-s",
        type=argparse_positive_float,
        default=DEFAULT_DURATION_S,
        help=(
            f"Bounded capture duration in seconds (default: {DEFAULT_DURATION_S}, "
            f"capped at {MAX_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--max-frames",
        type=_argparse_positive_int,
        default=DEFAULT_MAX_FRAMES,
        help=f"Maximum frames to capture before stopping early (default: {DEFAULT_MAX_FRAMES}).",
    )
    parser.add_argument(
        "--interface",
        type=argparse_interface_name,
        default=DEFAULT_WIFI_INTERFACE,
        help=f"Wi-Fi interface name (default: {DEFAULT_WIFI_INTERFACE}).",
    )
    parser.add_argument(
        "--con-mode-path",
        type=Path,
        default=Path(DEFAULT_CON_MODE_PATH),
        help=f"Path to prima con_mode sysfs node (default: {DEFAULT_CON_MODE_PATH}).",
    )
    parser.add_argument(
        "--usb-state-path",
        type=Path,
        default=Path(DEFAULT_USB_STATE_PATH),
        help=f"Path to Android USB gadget state sysfs node (default: {DEFAULT_USB_STATE_PATH}).",
    )
    parser.add_argument(
        "--usb-functions-path",
        type=Path,
        default=Path(DEFAULT_USB_FUNCTIONS_PATH),
        help=f"Path to Android USB gadget functions sysfs node (default: {DEFAULT_USB_FUNCTIONS_PATH}).",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help="Override lock file path.",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=None,
        help="Override latest JSON report path.",
    )
    parser.add_argument(
        "--history-path",
        type=Path,
        default=None,
        help="Override rotating JSONL history path.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_probe(
        execute=args.execute,
        duration_s=args.duration_s,
        max_frames=args.max_frames,
        interface=args.interface,
        con_mode_path=args.con_mode_path,
        usb_state_path=args.usb_state_path,
        usb_functions_path=args.usb_functions_path,
        lock_path=args.lock_file,
        report_path=args.report_path,
        history_path=args.history_path,
        module_ko=args.module_ko,
        stock_module_ko=args.stock_module_ko,
        module_name=args.module_name,
        proc_modules_path=args.proc_modules_path,
        expected_vermagic=args.expected_vermagic,
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))

    if report["status"] in (STATE_PASS, STATE_STANDBY):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
