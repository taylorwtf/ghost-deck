#!/usr/bin/env python3
"""Explicit, opt-in one-shot prima con_mode=4 monitor-mode smoke harness for TB-X704V.

Tests whether the stock Lenovo Tab 4 10 Plus (TB-X704V, MSM8953) ``prima``
Wi-Fi driver accepts ``con_mode=4`` (monitor persona) on ``wlan0`` and delivers
valid IEEE 802.11 radiotap frames over a raw ``AF_PACKET`` socket during a
strictly bounded 10-second window, with mandatory automatic rollback to
``con_mode=0`` and ``wlan0`` link-up restoration.

Guardrails:
- STRICTLY OPT-IN: Refuses to run unless invoked with ``--confirm-drop-wlan0``
  (``confirm_drop_wlan0=True``). Never auto-started by ``deck_supervisor.py`` or
  ``deck_watchdog.sh``, and never touches ``rf.db`` or ``:8400``.
- OUT-OF-BAND CONTROL REQUIRED: Verifies an active USB ADB control path and
  refuses Wi-Fi SSH or wireless TCP/TLS/mDNS ADB sessions before touching
  ``con_mode`` so the single-radio tablet is never stranded.
- DUAL-LAYER ROLLBACK: Arms a detached background shell timer BEFORE writing
  ``con_mode=4`` AND wraps capture in ``try/finally`` + ``SIGINT``/``SIGTERM``
  handlers so ``/sys/module/wlan/parameters/con_mode`` is restored to ``0`` and
  ``wlan0`` is brought back up even if the Python process crashes.
- ZERO-MOCK / OFFLINE-FIRST: Python 3 standard library only; validates real
  radiotap + 802.11 byte buffers and persists binary pass/fail verdicts and
  frame counts to ``/data/local/lab/wifi_monitor_smoke/`` for
  ``deck/lab/gates.py``.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import json
import math
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

try:
    from deck.lab.prima_con_mode import (
        CON_MODE_MONITOR,
        CON_MODE_STA,
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        read_con_mode,
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_dir,
        lab_runtime_path,
        utc_iso,
        write_json_atomic,
    )
    from deck.lab.validation import (
        argparse_bounded_float,
        argparse_int,
        require_bounded_float,
        require_int,
        require_non_negative_float,
    )
    from deck.lab.wifi_monitor_probe import (
        ARPHRD_ETHER,
        ARPHRD_IEEE80211_RADIOTAP,
        RADIOTAP_FLAG_BADFCS,
        Dot11Header,
        RadiotapHeader,
        parse_dot11_header,
        parse_radiotap_header,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from prima_con_mode import (  # type: ignore
        CON_MODE_MONITOR,
        CON_MODE_STA,
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        read_con_mode,
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
    )
    from runtime import (  # type: ignore
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_dir,
        lab_runtime_path,
        utc_iso,
        write_json_atomic,
    )
    from validation import (  # type: ignore
        argparse_bounded_float,
        argparse_int,
        require_bounded_float,
        require_int,
        require_non_negative_float,
    )
    from wifi_monitor_probe import (  # type: ignore
        ARPHRD_ETHER,
        ARPHRD_IEEE80211_RADIOTAP,
        RADIOTAP_FLAG_BADFCS,
        Dot11Header,
        RadiotapHeader,
        parse_dot11_header,
        parse_radiotap_header,
    )

MODULE_NAME = "wifi_monitor_smoke"
LATEST_SMOKE_FILENAME = "latest_smoke.json"
HISTORY_JSONL_FILENAME = "smoke_history.jsonl"

DEFAULT_DURATION_S = 10.0
MIN_DURATION_S = 0.1
MAX_DURATION_S = 10.0
DEFAULT_MAX_FRAMES = 64
DEFAULT_ROLLBACK_GRACE_S = 5.0
DEFAULT_SETTLE_TIMEOUT_S = 2.0
DEFAULT_SETTLE_POLL_S = 0.05
DEFAULT_POLL_TIMEOUT_S = 0.2
DEFAULT_MAX_HISTORY_BYTES = 2 * 1024 * 1024
DEFAULT_SYS_NET_ROOT = Path("/sys/class/net")
ETH_P_ALL = 0x0003

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_STANDBY = "STANDBY"

REASON_OK = "OK"
REASON_CONFIRM_DROP_REQUIRED = "CONFIRM_DROP_WLAN0_REQUIRED"
REASON_CON_MODE_MISSING = "CON_MODE_MISSING"
REASON_NO_RADIOTAP_FRAMES = "NO_RADIOTAP_FRAMES_OBSERVED"
REASON_ROLLBACK_TIMER_FAILED = "ROLLBACK_TIMER_ARM_FAILED"

UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "Live TB-X704V WCN3660B/prima 3.18.140 con_mode=4 monitor persona acceptance "
    "and radiotap frame emission require manual on-device ADB smoke execution.",
    "wlan0 STA link recovery latency after returning con_mode from 4 to 0 on "
    "stock LineageOS 18.1 requires on-device verification.",
)

# Detached shell fallback script invoked via positional arguments ($1=delay_s, $2=con_mode_path, $3=iface).
# Uses no string interpolation of paths or interface names, refuses symlinks, and restores con_mode=0 + link up.
_SHELL_ROLLBACK_SCRIPT = (
    'sleep "$1"; '
    'if [ ! -L "$2" ] && [ -f "$2" ]; then printf "0\\n" > "$2" 2>/dev/null || true; fi; '
    'ip link set dev "$3" up 2>/dev/null || true'
)

PathLike = Union[str, os.PathLike[str]]


class _SmokeInterrupted(BaseException):
    """Internal exception raised by SIGINT/SIGTERM handlers to trigger finally rollback."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"Interrupted by signal {signum}")


@dataclasses.dataclass(frozen=True)
class RadiotapValidationResult:
    """Structured outcome of validating a single captured raw byte buffer."""

    valid: bool
    reason: str
    badfcs: bool = False
    header: Optional[RadiotapHeader] = None
    dot11: Optional[Dot11Header] = None
    packet_len: int = 0


def validate_radiotap_buffer(packet: bytes) -> RadiotapValidationResult:
    """Validate a captured byte buffer as an IEEE 802.11 radiotap + MAC frame.

    Returns a structured ``RadiotapValidationResult`` distinguishing valid
    radiotap frames, BADFCS frames, and malformed/truncated buffers without
    raising exceptions.
    """
    if not isinstance(packet, (bytes, bytearray, memoryview)):
        return RadiotapValidationResult(
            valid=False,
            reason="NOT_BYTES",
            packet_len=0,
        )
    pkt_len = len(packet)
    if pkt_len < 8:
        return RadiotapValidationResult(
            valid=False,
            reason="TRUNCATED_RADIOTAP_HEADER",
            packet_len=pkt_len,
        )

    rt = parse_radiotap_header(packet)
    if rt is None:
        return RadiotapValidationResult(
            valid=False,
            reason="INVALID_RADIOTAP_HEADER",
            packet_len=pkt_len,
        )

    if rt.flags is not None and (rt.flags & RADIOTAP_FLAG_BADFCS):
        return RadiotapValidationResult(
            valid=False,
            reason="RADIOTAP_BADFCS",
            badfcs=True,
            header=rt,
            packet_len=pkt_len,
        )

    mac_payload = packet[rt.header_len :]
    dot11 = parse_dot11_header(mac_payload)
    if dot11 is None:
        return RadiotapValidationResult(
            valid=False,
            reason="INVALID_DOT11_HEADER",
            header=rt,
            packet_len=pkt_len,
        )

    return RadiotapValidationResult(
        valid=True,
        reason=REASON_OK,
        badfcs=False,
        header=rt,
        dot11=dot11,
        packet_len=pkt_len,
    )


@dataclasses.dataclass
class RollbackTimerHandle:
    """Handle for the detached background shell rollback timer process."""

    cmd: List[str]
    delay_s: int
    pid: Optional[int] = None
    process: Optional[subprocess.Popen[Any]] = None
    cancelled: bool = False
    cancel_error: Optional[str] = None

    def cancel(self) -> bool:
        """Terminate and reap the background shell timer if still running."""
        if self.cancelled:
            return True
        proc = self.process
        if proc is None:
            self.cancelled = True
            return True
        try:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            self.cancelled = True
            return True
        except OSError as exc:
            self.cancel_error = f"OS_ERROR:{exc.errno}:{exc}"
            return False


TimerSpawner = Callable[[Sequence[str]], RollbackTimerHandle]


def build_rollback_timer_cmd(
    *,
    delay_s: int,
    con_mode_path: PathLike,
    interface: str,
) -> List[str]:
    """Build the shell command list for the detached rollback timer."""
    validated_iface = validate_interface_name(interface, name="interface")
    validated_delay = require_int(delay_s, "delay_s", min_value=1, clamp=False)
    return [
        "/bin/sh",
        "-c",
        _SHELL_ROLLBACK_SCRIPT,
        "wifi_monitor_smoke_rollback",
        str(validated_delay),
        os.fspath(con_mode_path),
        validated_iface,
    ]


def default_timer_spawner(cmd: Sequence[str]) -> RollbackTimerHandle:
    """Spawn the detached background shell rollback timer process."""
    cmd_list = list(cmd)
    delay_s = int(cmd_list[4]) if len(cmd_list) > 4 else 15
    proc = subprocess.Popen(
        cmd_list,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return RollbackTimerHandle(
        cmd=cmd_list,
        delay_s=delay_s,
        pid=proc.pid,
        process=proc,
    )


def arm_rollback_timer(
    *,
    delay_s: int,
    con_mode_path: PathLike,
    interface: str,
    timer_spawner: TimerSpawner = default_timer_spawner,
) -> Tuple[Optional[RollbackTimerHandle], Optional[str]]:
    """Arm the detached background shell timer that restores ``con_mode=0`` and ``wlan0``."""
    cmd = build_rollback_timer_cmd(
        delay_s=delay_s,
        con_mode_path=con_mode_path,
        interface=interface,
    )
    try:
        handle = timer_spawner(cmd)
        return handle, None
    except OSError as exc:
        return None, f"{REASON_ROLLBACK_TIMER_FAILED}:OS_ERROR:{exc.errno}:{exc}"
    except Exception as exc:  # noqa: BLE001
        return None, f"{REASON_ROLLBACK_TIMER_FAILED}:{type(exc).__name__}:{exc}"


def _wait_for_iface_type(
    iface_type_path: Path,
    expected_type: int,
    *,
    settle_timeout_s: float = DEFAULT_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_SETTLE_POLL_S,
    error_prefix: str = "MONITOR",
    allow_unobserved_missing: bool = False,
) -> Optional[str]:
    """Poll ``<sys_net_root>/<iface>/type`` until it reports ``expected_type`` or times out."""
    deadline = time.monotonic() + max(0.0, float(settle_timeout_s))
    poll_s = max(0.001, float(settle_poll_s))
    last_error = f"{error_prefix}_IFACE_TYPE_UNOBSERVED:{iface_type_path}"
    saw_iface_type = False
    last_transient_missing = False

    while True:
        type_raw, type_err = read_text_no_symlink(iface_type_path)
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
            last_error = f"{error_prefix}_IFACE_TYPE_ERROR:EMPTY"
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
                    f"{error_prefix}_IFACE_TYPE_MISMATCH:"
                    f"type={iface_type}:expected={expected_type}"
                )

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            if allow_unobserved_missing and not saw_iface_type and last_transient_missing:
                return None
            return last_error
        time.sleep(min(poll_s, remaining))


class RawAfPacketCapture:
    """Bounded Linux ``AF_PACKET`` ``SOCK_RAW`` reader for monitor-mode smoke capture."""

    def __init__(self, interface: str, *, bufsize: int = 65535) -> None:
        self.interface = validate_interface_name(interface, name="interface")
        self.bufsize = require_int(bufsize, "bufsize", min_value=1, clamp=False)
        self._sock: Optional[socket.socket] = None

    def open(self) -> None:
        if not hasattr(socket, "AF_PACKET"):
            raise OSError(errno.EAFNOSUPPORT, "AF_PACKET unsupported on this platform")
        sock = socket.socket(
            socket.AF_PACKET,
            socket.SOCK_RAW,
            socket.htons(ETH_P_ALL),
        )
        try:
            sock.bind((self.interface, 0))
            sock.setblocking(False)
        except Exception:
            sock.close()
            raise
        self._sock = sock

    def recv(self, timeout_s: float = DEFAULT_POLL_TIMEOUT_S) -> Optional[Tuple[bytes, Any]]:
        if self._sock is None:
            return None
        try:
            readable, _, _ = select.select([self._sock], [], [], max(0.0, timeout_s))
        except InterruptedError:
            return None
        if not readable:
            return None
        try:
            pkt, addr = self._sock.recvfrom(self.bufsize)
        except (BlockingIOError, InterruptedError):
            return None
        if not pkt:
            return None
        return pkt, addr

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def _capture_bounded_frames(
    source: Any,
    *,
    duration_s: float,
    max_frames: int,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
) -> Dict[str, Any]:
    """Read and validate radiotap frames from ``source`` for up to ``duration_s`` seconds."""
    t0 = time.monotonic()
    deadline = t0 + duration_s

    raw_packets_received = 0
    valid_radiotap_frames = 0
    badfcs_frames = 0
    malformed_frames = 0
    non_radiotap_packets = 0
    frame_types: Dict[str, int] = {}
    observed_fields: Dict[str, bool] = {
        "tsft_us": False,
        "freq_mhz": False,
        "signal_dbm": False,
        "noise_dbm": False,
        "rate_mbps": False,
        "mcs": False,
        "vht": False,
    }

    source.open()
    try:
        while valid_radiotap_frames < max_frames:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            item = source.recv(min(remaining, poll_timeout_s))
            if item is None:
                continue

            addr: Any = None
            if isinstance(item, tuple) and len(item) == 2:
                first, second = item
                if isinstance(first, (bytes, bytearray, memoryview)):
                    pkt, addr = first, second
                else:
                    pkt = second
            else:
                pkt = item

            if not pkt:
                continue

            raw_packets_received += 1

            # If AF_PACKET sockaddr_ll is supplied, reject non-radiotap L2 frames.
            if (
                addr is not None
                and isinstance(addr, (tuple, list))
                and len(addr) >= 4
                and addr[3] != ARPHRD_IEEE80211_RADIOTAP
            ):
                non_radiotap_packets += 1
                continue

            res = validate_radiotap_buffer(pkt)
            if res.valid:
                valid_radiotap_frames += 1
                if res.dot11 is not None:
                    ft_name = res.dot11.frame_type_name
                    frame_types[ft_name] = frame_types.get(ft_name, 0) + 1
                if res.header is not None:
                    if res.header.tsft_us is not None:
                        observed_fields["tsft_us"] = True
                    if res.header.freq_mhz is not None:
                        observed_fields["freq_mhz"] = True
                    if res.header.signal_dbm is not None:
                        observed_fields["signal_dbm"] = True
                    if res.header.noise_dbm is not None:
                        observed_fields["noise_dbm"] = True
                    if res.header.rate_mbps is not None:
                        observed_fields["rate_mbps"] = True
                    if res.header.mcs is not None:
                        observed_fields["mcs"] = True
                    if res.header.vht is not None:
                        observed_fields["vht"] = True
            elif res.badfcs:
                badfcs_frames += 1
            else:
                malformed_frames += 1
    finally:
        source.close()

    elapsed_s = round(time.monotonic() - t0, 3)
    return {
        "capture_elapsed_s": elapsed_s,
        "raw_packets_received": raw_packets_received,
        "valid_radiotap_frames": valid_radiotap_frames,
        "badfcs_frames": badfcs_frames,
        "malformed_frames": malformed_frames,
        "non_radiotap_packets": non_radiotap_packets,
        "frame_types": frame_types,
        "observed_radiotap_fields": observed_fields,
    }


def _build_report(
    *,
    timestamp_utc: str,
    status: str,
    passed: bool,
    reason: str,
    confirm_drop_wlan0: bool,
    interface: str,
    duration_s: float,
    max_frames: int,
    con_mode_path: PathLike,
    con_mode_before: Optional[int] = None,
    con_mode_during: Optional[int] = None,
    con_mode_after: Optional[int] = None,
    firmware_accepted_monitor: bool = False,
    radiotap_iface_ready: bool = False,
    raw_packets_received: int = 0,
    valid_radiotap_frames: int = 0,
    badfcs_frames: int = 0,
    malformed_frames: int = 0,
    non_radiotap_packets: int = 0,
    capture_elapsed_s: Optional[float] = None,
    frame_types: Optional[Dict[str, int]] = None,
    observed_radiotap_fields: Optional[Dict[str, bool]] = None,
    rollback_attempted: bool = False,
    rollback_verified: bool = False,
    iface_up_after_rollback: Optional[bool] = None,
    rollback_timer_armed: bool = False,
    rollback_timer_cancelled: Optional[bool] = None,
    rollback_timer_delay_s: Optional[int] = None,
    preflight: Optional[Dict[str, Any]] = None,
    lock: Optional[Dict[str, Any]] = None,
    failures: Optional[List[str]] = None,
) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "timestamp_utc": timestamp_utc,
        "module": MODULE_NAME,
        "status": status,
        "passed": bool(passed),
        "reason": reason,
        "confirm_drop_wlan0": bool(confirm_drop_wlan0),
        "interface": interface,
        "duration_s": duration_s,
        "max_frames": max_frames,
        "con_mode_path": os.fspath(con_mode_path),
        "con_mode_before": con_mode_before,
        "con_mode_during": con_mode_during,
        "con_mode_after": con_mode_after,
        "firmware_accepted_monitor": bool(firmware_accepted_monitor),
        "radiotap_iface_ready": bool(radiotap_iface_ready),
        "raw_packets_received": int(raw_packets_received),
        "valid_radiotap_frames": int(valid_radiotap_frames),
        "badfcs_frames": int(badfcs_frames),
        "malformed_frames": int(malformed_frames),
        "non_radiotap_packets": int(non_radiotap_packets),
        "capture_elapsed_s": capture_elapsed_s,
        "frame_types": dict(frame_types) if frame_types is not None else {},
        "observed_radiotap_fields": (
            dict(observed_radiotap_fields) if observed_radiotap_fields is not None else {}
        ),
        "rollback_attempted": bool(rollback_attempted),
        "rollback_verified": bool(rollback_verified),
        "iface_up_after_rollback": iface_up_after_rollback,
        "rollback_timer_armed": bool(rollback_timer_armed),
        "rollback_timer_cancelled": rollback_timer_cancelled,
        "rollback_timer_delay_s": rollback_timer_delay_s,
        "failures": list(failures) if failures is not None else [],
        "unverified_on_device_assumptions": list(UNVERIFIED_ON_DEVICE_ASSUMPTIONS),
    }
    if preflight is not None:
        report["preflight"] = preflight
    if lock is not None:
        report["lock"] = lock
    return report


def run_smoke(
    *,
    confirm_drop_wlan0: bool = False,
    duration_s: float = DEFAULT_DURATION_S,
    max_frames: int = DEFAULT_MAX_FRAMES,
    interface: str = DEFAULT_WIFI_INTERFACE,
    con_mode_path: PathLike = DEFAULT_CON_MODE_PATH,
    usb_state_path: PathLike = DEFAULT_USB_STATE_PATH,
    usb_functions_path: PathLike = DEFAULT_USB_FUNCTIONS_PATH,
    sys_net_root: PathLike = DEFAULT_SYS_NET_ROOT,
    settle_timeout_s: float = DEFAULT_SETTLE_TIMEOUT_S,
    settle_poll_s: float = DEFAULT_SETTLE_POLL_S,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    rollback_grace_s: float = DEFAULT_ROLLBACK_GRACE_S,
    env: Optional[Mapping[str, str]] = None,
    command_runner: CommandRunner = default_command_runner,
    timer_spawner: TimerSpawner = default_timer_spawner,
    packet_source: Optional[Any] = None,
    out_dir: Optional[PathLike] = None,
    lock_path: Optional[PathLike] = None,
    max_history_bytes: int = DEFAULT_MAX_HISTORY_BYTES,
    install_signal_handlers: bool = True,
) -> Dict[str, Any]:
    """Execute the explicit opt-in bounded ``prima con_mode=4`` smoke test."""
    timestamp_utc = utc_iso()
    source_env = os.environ if env is None else env

    validated_iface = validate_interface_name(interface, name="interface")
    validated_duration = require_bounded_float(
        duration_s,
        "duration_s",
        min_value=MIN_DURATION_S,
        max_value=MAX_DURATION_S,
        clamp=False,
    )
    validated_max_frames = require_int(max_frames, "max_frames", min_value=1, clamp=False)
    validated_grace = require_non_negative_float(rollback_grace_s, "rollback_grace_s")

    resolved_out_dir = (
        Path(out_dir) if out_dir is not None else lab_runtime_dir(MODULE_NAME, env=source_env)
    )
    resolved_report = resolved_out_dir / LATEST_SMOKE_FILENAME
    resolved_history = resolved_out_dir / HISTORY_JSONL_FILENAME
    resolved_lock = (
        Path(lock_path) if lock_path is not None else default_con_mode_lockfile(env=source_env)
    )

    def _persist(rep: Dict[str, Any]) -> Dict[str, Any]:
        try:
            write_json_atomic(resolved_report, rep)
        except OSError as exc:
            rep["report_write_error"] = (
                f"UNSAFE_SYMLINK:{resolved_report}"
                if exc.errno == errno.ELOOP
                else f"WRITE_ERROR:{exc.errno}:{resolved_report}"
            )
        writer = RotatingJsonlWriter(
            resolved_history,
            max_total_bytes=max_history_bytes,
            backup_count=2,
        )
        append_res = writer.try_append(
            {
                "timestamp_utc": rep["timestamp_utc"],
                "status": rep["status"],
                "passed": rep["passed"],
                "reason": rep["reason"],
                "interface": rep["interface"],
                "duration_s": rep["duration_s"],
                "con_mode_before": rep["con_mode_before"],
                "con_mode_during": rep["con_mode_during"],
                "con_mode_after": rep["con_mode_after"],
                "firmware_accepted_monitor": rep["firmware_accepted_monitor"],
                "valid_radiotap_frames": rep["valid_radiotap_frames"],
                "raw_packets_received": rep["raw_packets_received"],
                "rollback_verified": rep["rollback_verified"],
                "failures": rep["failures"],
            }
        )
        if not append_res.ok:
            rep["history_write_error"] = append_res.reason
        return rep

    # 1. Explicit safety flag enforcement (refuse before touching hardware, locks, or timers)
    if not confirm_drop_wlan0:
        return _build_report(
            timestamp_utc=timestamp_utc,
            status=STATUS_STANDBY,
            passed=False,
            reason=REASON_CONFIRM_DROP_REQUIRED,
            confirm_drop_wlan0=False,
            interface=validated_iface,
            duration_s=validated_duration,
            max_frames=validated_max_frames,
            con_mode_path=con_mode_path,
            failures=[REASON_CONFIRM_DROP_REQUIRED],
        )

    # 2. Acquire shared prima con_mode lock so concurrent probes cannot collide
    lock = LabInstanceLock(resolved_lock)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return _build_report(
            timestamp_utc=timestamp_utc,
            status=STATUS_STANDBY,
            passed=False,
            reason=lock_res.reason,
            confirm_drop_wlan0=True,
            interface=validated_iface,
            duration_s=validated_duration,
            max_frames=validated_max_frames,
            con_mode_path=con_mode_path,
            lock=lock_res.to_dict(),
            failures=[lock_res.reason],
        )

    try:
        # 3. Fail closed on symlinked sysfs or report targets
        iface_type_path = sysfs_iface_type_path(sys_net_root, validated_iface)
        for candidate in (
            con_mode_path,
            usb_state_path,
            usb_functions_path,
            iface_type_path,
            resolved_report,
        ):
            if os.path.islink(os.fspath(candidate)):
                return _build_report(
                    timestamp_utc=timestamp_utc,
                    status=STATUS_STANDBY,
                    passed=False,
                    reason=REASON_UNSAFE_SYMLINK,
                    confirm_drop_wlan0=True,
                    interface=validated_iface,
                    duration_s=validated_duration,
                    max_frames=validated_max_frames,
                    con_mode_path=con_mode_path,
                    lock=lock_res.to_dict(),
                    failures=[f"UNSAFE_SYMLINK:{candidate}"],
                )

        # 4. Verify out-of-band control path (USB ADB active, not Wi-Fi SSH / wireless ADB)
        transport = check_transport_safety(
            env=source_env,
            usb_state_path=usb_state_path,
            usb_functions_path=usb_functions_path,
            command_runner=command_runner,
        )
        con_mode_before, read_err = read_con_mode(con_mode_path)
        con_mode_exists = read_err is None or not read_err.startswith("MISSING_FILE:")
        preflight: Dict[str, Any] = {
            "transport": transport,
            "con_mode_exists": con_mode_exists,
            "con_mode_read_error": read_err,
            "af_packet_supported": hasattr(socket, "AF_PACKET"),
        }

        if not transport["safe"]:
            refusal_reason = str(transport["reason"])
            return _persist(
                _build_report(
                    timestamp_utc=timestamp_utc,
                    status=STATUS_FAIL,
                    passed=False,
                    reason=refusal_reason,
                    confirm_drop_wlan0=True,
                    interface=validated_iface,
                    duration_s=validated_duration,
                    max_frames=validated_max_frames,
                    con_mode_path=con_mode_path,
                    con_mode_before=con_mode_before,
                    con_mode_after=con_mode_before,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                    failures=[refusal_reason],
                )
            )

        if not con_mode_exists:
            return _persist(
                _build_report(
                    timestamp_utc=timestamp_utc,
                    status=STATUS_STANDBY,
                    passed=False,
                    reason=REASON_CON_MODE_MISSING,
                    confirm_drop_wlan0=True,
                    interface=validated_iface,
                    duration_s=validated_duration,
                    max_frames=validated_max_frames,
                    con_mode_path=con_mode_path,
                    con_mode_before=None,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                    failures=[REASON_CON_MODE_MISSING],
                )
            )

        if read_err is not None:
            return _persist(
                _build_report(
                    timestamp_utc=timestamp_utc,
                    status=STATUS_FAIL,
                    passed=False,
                    reason=read_err,
                    confirm_drop_wlan0=True,
                    interface=validated_iface,
                    duration_s=validated_duration,
                    max_frames=validated_max_frames,
                    con_mode_path=con_mode_path,
                    con_mode_before=None,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                    failures=[read_err],
                )
            )

        # 5. Arm detached background shell rollback timer BEFORE mutating con_mode
        timer_delay_s = max(1, int(math.ceil(validated_duration + validated_grace)))
        timer_handle, timer_err = arm_rollback_timer(
            delay_s=timer_delay_s,
            con_mode_path=con_mode_path,
            interface=validated_iface,
            timer_spawner=timer_spawner,
        )
        if timer_err is not None or timer_handle is None:
            err_msg = timer_err or REASON_ROLLBACK_TIMER_FAILED
            return _persist(
                _build_report(
                    timestamp_utc=timestamp_utc,
                    status=STATUS_FAIL,
                    passed=False,
                    reason=err_msg,
                    confirm_drop_wlan0=True,
                    interface=validated_iface,
                    duration_s=validated_duration,
                    max_frames=validated_max_frames,
                    con_mode_path=con_mode_path,
                    con_mode_before=con_mode_before,
                    con_mode_after=con_mode_before,
                    rollback_timer_armed=False,
                    rollback_timer_delay_s=timer_delay_s,
                    preflight=preflight,
                    lock=lock_res.to_dict(),
                    failures=[err_msg],
                )
            )

        # 6. Enter monitor mode (con_mode=4), capture bounded AF_PACKET frames, and ALWAYS roll back
        failures: List[str] = []
        con_mode_during: Optional[int] = None
        con_mode_after: Optional[int] = None
        firmware_accepted_monitor = False
        radiotap_iface_ready = False
        rollback_attempted = False
        rollback_verified = False
        iface_up_after_rollback: Optional[bool] = None
        rollback_timer_cancelled: Optional[bool] = None

        capture_stats: Dict[str, Any] = {
            "capture_elapsed_s": None,
            "raw_packets_received": 0,
            "valid_radiotap_frames": 0,
            "badfcs_frames": 0,
            "malformed_frames": 0,
            "non_radiotap_packets": 0,
            "frame_types": {},
            "observed_radiotap_fields": {},
        }

        in_main_thread = (
            install_signal_handlers and threading.current_thread() is threading.main_thread()
        )
        prev_sigint = None
        prev_sigterm = None

        def _handle_signal(signum: int, _frame: Any) -> None:
            raise _SmokeInterrupted(signum)

        if in_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        try:
            write_err = write_con_mode(con_mode_path, CON_MODE_MONITOR)
            if write_err is not None:
                failures.append(f"CON_MODE_WRITE_ERROR:{write_err}")
            else:
                con_mode_during, during_err = read_con_mode(con_mode_path)
                if during_err is not None:
                    failures.append(f"CON_MODE_READBACK_ERROR:{during_err}")
                elif con_mode_during != CON_MODE_MONITOR:
                    failures.append(f"FIRMWARE_REJECTED_MONITOR:got={con_mode_during}")
                else:
                    settle_err: Optional[str] = None
                    if packet_source is None:
                        settle_err = _wait_for_iface_type(
                            iface_type_path,
                            ARPHRD_IEEE80211_RADIOTAP,
                            settle_timeout_s=settle_timeout_s,
                            settle_poll_s=settle_poll_s,
                            error_prefix="MONITOR",
                        )
                    if settle_err is not None:
                        failures.append(f"MONITOR_SETTLE_FAILED:{settle_err}")
                    else:
                        radiotap_iface_ready = True
                        up_ok, up_err = bring_interface_up(
                            validated_iface,
                            command_runner=command_runner,
                            retry_timeout_s=settle_timeout_s,
                            retry_poll_s=settle_poll_s,
                        )
                        if not up_ok:
                            failures.append(f"IFACE_UP_MONITOR_FAILED:{up_err}")
                        else:
                            firmware_accepted_monitor = True
                            source = (
                                packet_source
                                if packet_source is not None
                                else RawAfPacketCapture(validated_iface)
                            )
                            capture_stats = _capture_bounded_frames(
                                source,
                                duration_s=validated_duration,
                                max_frames=validated_max_frames,
                                poll_timeout_s=poll_timeout_s,
                            )
                            if capture_stats["valid_radiotap_frames"] <= 0:
                                failures.append(REASON_NO_RADIOTAP_FRAMES)
        except _SmokeInterrupted as exc:
            failures.append(f"SIGNAL_INTERRUPTED:{exc.signum}")
        except Exception as exc:  # noqa: BLE001 - mandatory rollback on any exception
            failures.append(f"CAPTURE_EXCEPTION:{type(exc).__name__}:{exc}")
        finally:
            if in_main_thread:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                rollback_attempted = True
                restore_write_err = write_con_mode(con_mode_path, CON_MODE_STA)
                if restore_write_err is not None:
                    failures.append(f"ROLLBACK_CON_MODE_WRITE_ERROR:{restore_write_err}")

                restore_settle_err: Optional[str] = None
                if packet_source is None:
                    restore_settle_err = _wait_for_iface_type(
                        iface_type_path,
                        ARPHRD_ETHER,
                        settle_timeout_s=settle_timeout_s,
                        settle_poll_s=settle_poll_s,
                        error_prefix="ROLLBACK",
                        allow_unobserved_missing=True,
                    )
                    if restore_settle_err is not None:
                        failures.append(restore_settle_err)

                if restore_settle_err is None:
                    up_ok, up_err = bring_interface_up(
                        validated_iface,
                        command_runner=command_runner,
                        retry_timeout_s=settle_timeout_s,
                        retry_poll_s=settle_poll_s,
                    )
                    iface_up_after_rollback = up_ok
                    if not up_ok:
                        failures.append(f"ROLLBACK_IFACE_UP_FAILED:{up_err}")
                else:
                    iface_up_after_rollback = False

                con_mode_after, after_err = read_con_mode(con_mode_path)
                if after_err is not None:
                    failures.append(f"ROLLBACK_CON_MODE_READBACK_ERROR:{after_err}")
                elif con_mode_after != CON_MODE_STA:
                    failures.append(f"ROLLBACK_CON_MODE_MISMATCH:got={con_mode_after}")

                rollback_verified = (
                    restore_write_err is None
                    and restore_settle_err is None
                    and con_mode_after == CON_MODE_STA
                    and iface_up_after_rollback is True
                )
            finally:
                # Cancel the detached shell rollback timer if Python rollback succeeded;
                # if Python rollback failed, leave the timer armed as a second-chance safety net.
                if rollback_verified:
                    rollback_timer_cancelled = timer_handle.cancel()
                else:
                    rollback_timer_cancelled = False
                if in_main_thread:
                    if prev_sigint is not None:
                        signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigterm is not None:
                        signal.signal(signal.SIGTERM, prev_sigterm)

        passed = (
            not failures
            and firmware_accepted_monitor
            and capture_stats["valid_radiotap_frames"] > 0
            and rollback_verified
        )
        status = STATUS_PASS if passed else STATUS_FAIL
        reason = REASON_OK if passed else (failures[0] if failures else "SMOKE_FAILED")

        return _persist(
            _build_report(
                timestamp_utc=timestamp_utc,
                status=status,
                passed=passed,
                reason=reason,
                confirm_drop_wlan0=True,
                interface=validated_iface,
                duration_s=validated_duration,
                max_frames=validated_max_frames,
                con_mode_path=con_mode_path,
                con_mode_before=con_mode_before,
                con_mode_during=con_mode_during,
                con_mode_after=con_mode_after,
                firmware_accepted_monitor=firmware_accepted_monitor,
                radiotap_iface_ready=radiotap_iface_ready,
                raw_packets_received=capture_stats["raw_packets_received"],
                valid_radiotap_frames=capture_stats["valid_radiotap_frames"],
                badfcs_frames=capture_stats["badfcs_frames"],
                malformed_frames=capture_stats["malformed_frames"],
                non_radiotap_packets=capture_stats["non_radiotap_packets"],
                capture_elapsed_s=capture_stats["capture_elapsed_s"],
                frame_types=capture_stats["frame_types"],
                observed_radiotap_fields=capture_stats["observed_radiotap_fields"],
                rollback_attempted=rollback_attempted,
                rollback_verified=rollback_verified,
                iface_up_after_rollback=iface_up_after_rollback,
                rollback_timer_armed=True,
                rollback_timer_cancelled=rollback_timer_cancelled,
                rollback_timer_delay_s=timer_delay_s,
                preflight=preflight,
                lock=lock_res.to_dict(),
                failures=failures,
            )
        )
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Explicit, opt-in one-shot prima con_mode=4 monitor-mode smoke harness "
            "for TB-X704V. Drops wlan0 STA connectivity for up to 10 seconds and "
            "automatically rolls back to con_mode=0. Requires --confirm-drop-wlan0 "
            "and an active USB ADB control path."
        )
    )
    parser.add_argument(
        "--confirm-drop-wlan0",
        action="store_true",
        help="Explicitly confirm dropping wlan0 STA connectivity for the bounded smoke test.",
    )
    parser.add_argument(
        "--duration-s",
        type=argparse_bounded_float(
            min_value=MIN_DURATION_S,
            max_value=MAX_DURATION_S,
            name="duration_s",
        ),
        default=DEFAULT_DURATION_S,
        help=(
            f"Bounded monitor capture window in seconds "
            f"(default: {DEFAULT_DURATION_S}, max: {MAX_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--max-frames",
        type=argparse_int(min_value=1, name="max_frames"),
        default=DEFAULT_MAX_FRAMES,
        help=f"Stop early after N valid radiotap frames (default: {DEFAULT_MAX_FRAMES}).",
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
        help=(
            "Path to Android USB gadget functions sysfs node "
            f"(default: {DEFAULT_USB_FUNCTIONS_PATH})."
        ),
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=(
            "Override smoke artifact directory "
            "(default: /data/local/lab/wifi_monitor_smoke)."
        ),
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help=f"Override shared con_mode lockfile (default: {DEFAULT_CON_MODE_LOCKFILE}).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_smoke(
        confirm_drop_wlan0=args.confirm_drop_wlan0,
        duration_s=args.duration_s,
        max_frames=args.max_frames,
        interface=args.interface,
        con_mode_path=args.con_mode_path,
        usb_state_path=args.usb_state_path,
        usb_functions_path=args.usb_functions_path,
        out_dir=args.out_dir,
        lock_path=args.lock_file,
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))

    if report["status"] == STATUS_PASS and report["passed"] is True:
        return 0
    if report["reason"] == REASON_CONFIRM_DROP_REQUIRED:
        return 2
    return 1


__all__ = [
    "DEFAULT_DURATION_S",
    "DEFAULT_MAX_FRAMES",
    "DEFAULT_ROLLBACK_GRACE_S",
    "HISTORY_JSONL_FILENAME",
    "LATEST_SMOKE_FILENAME",
    "MAX_DURATION_S",
    "MIN_DURATION_S",
    "MODULE_NAME",
    "REASON_CONFIRM_DROP_REQUIRED",
    "REASON_CON_MODE_MISSING",
    "REASON_NO_RADIOTAP_FRAMES",
    "REASON_OK",
    "REASON_ROLLBACK_TIMER_FAILED",
    "RadiotapValidationResult",
    "RawAfPacketCapture",
    "RollbackTimerHandle",
    "STATUS_FAIL",
    "STATUS_PASS",
    "STATUS_STANDBY",
    "arm_rollback_timer",
    "build_arg_parser",
    "build_rollback_timer_cmd",
    "main",
    "run_smoke",
    "validate_radiotap_buffer",
]


if __name__ == "__main__":
    sys.exit(main())
