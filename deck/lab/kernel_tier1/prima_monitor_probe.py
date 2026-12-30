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
import atexit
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
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_OPT_IN,
        LAB_MODULE_NAME,
        REASON_CON_MODE_MISSING,
        REASON_DRY_RUN,
        REASON_OPT_IN_DISABLED,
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
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        detect_wireless_tcp_adb as _detect_wireless_tcp_adb,
        parse_adb_usb_devices as _parse_adb_usb_devices,
        read_con_mode,
        read_text_no_symlink as _read_text_no_symlink,
        validate_restore_con_mode,
        write_con_mode,
        write_text_no_symlink as _write_text_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
    )
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_OPT_IN,
        LAB_MODULE_NAME,
        REASON_CON_MODE_MISSING,
        REASON_DRY_RUN,
        REASON_OPT_IN_DISABLED,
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
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        detect_wireless_tcp_adb as _detect_wireless_tcp_adb,
        parse_adb_usb_devices as _parse_adb_usb_devices,
        read_con_mode,
        read_text_no_symlink as _read_text_no_symlink,
        validate_restore_con_mode,
        write_con_mode,
        write_text_no_symlink as _write_text_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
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

_TCPDUMP_CAPTURED_RE = re.compile(r"(\d+)\s+packets?\s+captured", re.IGNORECASE)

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


def _read_state_json_no_symlink(
    path: Path,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read JSON crash-recovery breadcrumb without following symlinks.

    Fails closed with ``(None, "UNSAFE_SYMLINK:...")`` if ``path`` is a symlink
    or triggers ``ELOOP``. Treats missing or malformed non-symlink files as
    absent state ``(None, None)``.
    """
    raw_text, read_err = _read_text_no_symlink(path)
    if read_err is not None:
        if read_err.startswith("UNSAFE_SYMLINK:") or read_err.startswith(
            f"OPEN_ERROR:{errno.ELOOP}:"
        ) or read_err.startswith(f"READ_ERROR:{errno.ELOOP}:"):
            return None, f"UNSAFE_SYMLINK:{os.fspath(path)}"
        return None, None
    if raw_text is None:
        return None, None
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None, None
    return (data, None) if isinstance(data, dict) else (None, None)


def _clear_state_file(path: Path) -> None:
    """Remove non-symlink crash-recovery breadcrumb file if present."""
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return
    try:
        os.unlink(p_str)
    except OSError:
        pass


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
    frame_lines = [
        line
        for line in stdout.splitlines()
        if line.strip() and not line.strip().startswith("tcpdump:")
    ]
    return len(frame_lines)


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
) -> Tuple[Optional[int], Optional[str]]:
    iface_type_path = Path(sys_net_root) / interface / "type"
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
        interface,
        "-y",
        "IEEE802_11_RADIO",
        "-c",
        str(max(1, int(max_frames))),
        "-nn",
        "-e",
        "-l",
    ]
    res = command_runner(cmd, duration_s)
    if res.timed_out:
        return _parse_tcpdump_frame_count(res.stdout, res.stderr), None
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip().splitlines()
        msg = detail[0] if detail else f"rc={res.returncode}"
        return None, f"TCPDUMP_ERROR:{res.returncode}:{msg}"
    return _parse_tcpdump_frame_count(res.stdout, res.stderr), None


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
    if not hasattr(socket, "AF_PACKET"):
        return None, "AF_PACKET_UNSUPPORTED"

    iface_type_path = Path(sys_net_root) / interface / "type"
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
        sock.bind((interface, 0))
        sock.setblocking(False)
        deadline = time.monotonic() + duration_s
        observed = 0
        while observed < max_frames:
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


def _clamp_duration(duration_s: float) -> float:
    return max(MIN_DURATION_S, min(MAX_DURATION_S, float(duration_s)))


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
    state_path: Optional[Path] = None,
    max_history_bytes: int = 2 * 1024 * 1024,
) -> Dict[str, Any]:
    """Run the opt-in ADB-safe prima ``con_mode=4`` monitor-mode probe."""
    timestamp = _utc_now_iso()
    source_env = os.environ if env is None else env
    bounded_duration = _clamp_duration(duration_s)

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
    resolved_state = (
        state_path
        if state_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, "con_mode_state.json", env=source_env)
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
        for candidate in (
            con_mode_path,
            usb_state_path,
            usb_functions_path,
            resolved_report,
            resolved_state,
        ):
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
            writer.append(
                {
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
            )
            return rep

        if not con_mode_exists:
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

        # Execute mode: resolve restore target, persist crash-recovery state,
        # toggle con_mode=4, capture, and restore prior con_mode only if entered.
        if con_mode_before == MONITOR_CON_MODE:
            prior_state, state_read_err = _read_state_json_no_symlink(resolved_state)
            if state_read_err is not None:
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_STANDBY,
                        reason=REASON_UNSAFE_SYMLINK,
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
                        failures=[state_read_err],
                        lock=lock_res.to_dict(),
                    )
                )
            restore_target = validate_restore_con_mode(
                prior_state.get("original_con_mode") if prior_state else None
            )
        else:
            restore_target = validate_restore_con_mode(con_mode_before)

        state_write_err = _atomic_write_json(
            resolved_state,
            {
                "active": True,
                "pid": os.getpid(),
                "con_mode_path": os.fspath(con_mode_path),
                "original_con_mode": restore_target,
                "target_con_mode": MONITOR_CON_MODE,
                "ts": time.time(),
                "utc": timestamp,
            },
        )
        if state_write_err is not None:
            is_symlink_err = state_write_err.startswith(
                "UNSAFE_SYMLINK:"
            ) or state_write_err.startswith(f"WRITE_ERROR:{errno.ELOOP}:")
            if is_symlink_err:
                return _persist(
                    _base_report(
                        timestamp=timestamp,
                        status=STATE_STANDBY,
                        reason=REASON_UNSAFE_SYMLINK,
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
                        failures=[state_write_err],
                        lock=lock_res.to_dict(),
                    )
                )
            fail_reason = f"STATE_WRITE_ERROR:{state_write_err}"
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
                    con_mode_during=None,
                    con_mode_after=con_mode_before,
                    radiotap_frames_observed=None,
                    wifi_recovered=None,
                    preflight=preflight,
                    failures=[fail_reason],
                    lock=lock_res.to_dict(),
                )
            )

        failures: List[str] = []
        con_mode_during: Optional[int] = None
        con_mode_after: Optional[int] = None
        radiotap_frames_observed: Optional[int] = None
        wifi_recovered: Optional[bool] = None
        monitor_entered: bool = False
        needs_restore: bool = False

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

        iface_type_path = Path(sys_net_root) / interface / "type"

        def _atexit_restore() -> None:  # pragma: no cover - interpreter shutdown safety net
            if not needs_restore:
                return
            try:
                err = write_con_mode(con_mode_path, restore_target)
                if err is None:
                    settle_err_exit: Optional[str] = None
                    if capture_fn is None and restore_target == STA_CON_MODE:
                        settle_err_exit = _wait_for_iface_type(
                            iface_type_path,
                            ARPHRD_ETHER,
                            settle_timeout_s=settle_timeout_s,
                            settle_poll_s=settle_poll_s,
                            error_prefix="RESTORE",
                            allow_unobserved_missing=True,
                        )
                    if settle_err_exit is None:
                        up_ok_exit, _ = bring_interface_up(
                            interface,
                            command_runner=command_runner,
                            retry_timeout_s=settle_timeout_s,
                            retry_poll_s=settle_poll_s,
                        )
                        after_val_exit, after_err_exit = read_con_mode(con_mode_path)
                        if (
                            after_err_exit is None
                            and after_val_exit == restore_target
                            and up_ok_exit
                        ):
                            _clear_state_file(resolved_state)
            except Exception:
                pass

        atexit.register(_atexit_restore)

        try:
            write_err = write_con_mode(con_mode_path, MONITOR_CON_MODE)
            if write_err is not None:
                failures.append(f"CON_MODE_SET_WRITE_ERROR:{write_err}")
            else:
                monitor_entered = True
                needs_restore = True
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
                                frames, cap_err = capture_fn(interface, bounded_duration, max_frames)
                            elif capture_tools["tcpdump_available"] and capture_tools["tcpdump_path"]:
                                frames, cap_err = _capture_with_tcpdump(
                                    interface,
                                    bounded_duration,
                                    max_frames,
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
                                    max_frames,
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
        except _ProbeInterrupted as exc:
            failures.append(f"SIGNAL_INTERRUPTED:{exc.signum}")
        except Exception as exc:  # noqa: BLE001 - must always restore prior con_mode if entered
            failures.append(f"CAPTURE_EXCEPTION:{type(exc).__name__}:{exc}")
        finally:
            try:
                if not monitor_entered:
                    _clear_state_file(resolved_state)
                    atexit.unregister(_atexit_restore)
                    con_mode_after = con_mode_before
                    wifi_recovered = None
                else:
                    if in_main_thread:
                        signal.signal(signal.SIGINT, signal.SIG_IGN)
                        signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    restore_write_err = write_con_mode(con_mode_path, restore_target)
                    if restore_write_err is not None:
                        failures.append(f"RESTORE_CON_MODE_WRITE_ERROR:{restore_write_err}")

                    restore_settle_err: Optional[str] = None
                    if capture_fn is None and restore_target == STA_CON_MODE:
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
                    elif con_mode_after != restore_target:
                        failures.append(f"RESTORE_CON_MODE_MISMATCH:got={con_mode_after}")

                    wifi_recovered = (
                        restore_write_err is None
                        and restore_settle_err is None
                        and con_mode_after == restore_target
                        and restore_up_ok
                    )
                    if wifi_recovered:
                        needs_restore = False
                        _clear_state_file(resolved_state)
                        atexit.unregister(_atexit_restore)
            finally:
                if in_main_thread:
                    if prev_sigint is not None:
                        signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigterm is not None:
                        signal.signal(signal.SIGTERM, prev_sigterm)

        status = STATE_FAIL if failures else STATE_PASS
        reason = failures[0] if failures else "OK"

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
            )
        )
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "ADB-safe zero-rebuild con_mode=4 monitor-mode probe for TB-X704V prima 3.18.140. "
            f"Requires {ENV_OPT_IN}=1 (and --execute to mutate con_mode)."
        )
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually toggle con_mode=4, capture radiotap frames, and restore con_mode=0.",
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        default=DEFAULT_DURATION_S,
        help=(
            f"Bounded capture duration in seconds (default: {DEFAULT_DURATION_S}, "
            f"capped at {MAX_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--max-frames",
        type=int,
        default=DEFAULT_MAX_FRAMES,
        help=f"Maximum frames to capture before stopping early (default: {DEFAULT_MAX_FRAMES}).",
    )
    parser.add_argument(
        "--interface",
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
