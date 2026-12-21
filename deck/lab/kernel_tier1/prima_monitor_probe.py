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
import dataclasses
import datetime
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
ARPHRD_IEEE80211_RADIOTAP = 803
MIN_80211_PAYLOAD_BYTES = 10
DEFAULT_SYS_NET_ROOT = Path("/sys/class/net")

_SSH_ENV_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
_TCP_SERIAL_RE = re.compile(r"^[0-9a-fA-F.:]+:\d+$")
_TCPDUMP_CAPTURED_RE = re.compile(r"(\d+)\s+packets?\s+captured", re.IGNORECASE)

PRIMA_MONITOR_UNVERIFIED_ASSUMPTIONS: Tuple[str, ...] = (
    *UNVERIFIED_HARDWARE_ASSUMPTIONS,
    "Whether the stock TB-X704V WCN3660B/prima 3.18.140 firmware accepts "
    "con_mode=4 and emits 802.11 radiotap frames without kernel rebuild.",
)


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """Structured result from running an external OS command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


CommandRunner = Callable[[Sequence[str], float], CommandResult]
WhichFn = Callable[[str], Optional[str]]
CaptureFn = Callable[[str, float, int], Tuple[Optional[int], Optional[str]]]


class _ProbeInterrupted(BaseException):
    """Internal exception raised by SIGINT/SIGTERM handlers to trigger finally cleanup."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"Interrupted by signal {signum}")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_command_runner(cmd: Sequence[str], timeout_s: float = 10.0) -> CommandResult:
    """Execute a command via ``subprocess.run`` without shell interpolation."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return CommandResult(
            returncode=124,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
        )
    except FileNotFoundError:
        return CommandResult(returncode=127, stdout="", stderr=f"NOT_FOUND:{cmd[0]}")
    except OSError as exc:
        return CommandResult(returncode=126, stdout="", stderr=f"OS_ERROR:{exc.errno}:{exc}")


def _read_text_no_symlink(path: Path) -> Tuple[Optional[str], Optional[str]]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return None, f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return None, f"MISSING_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"READ_ERROR:{exc.errno}:{p_str}"


def _write_text_no_symlink(path: Path, content: str) -> Optional[str]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return f"MISSING_FILE:{p_str}"

    flags = os.O_WRONLY | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode("ascii"))
            fh.flush()
    except OSError as exc:
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def read_con_mode(con_mode_path: Path) -> Tuple[Optional[int], Optional[str]]:
    """Read integer ``con_mode`` from sysfs without following symlinks."""
    raw, err = _read_text_no_symlink(con_mode_path)
    if err is not None or raw is None:
        return None, err
    stripped = raw.strip()
    try:
        return int(stripped, 0), None
    except ValueError:
        return None, f"INVALID_CON_MODE_VALUE:{stripped!r}"


def write_con_mode(con_mode_path: Path, mode: int) -> Optional[str]:
    """Write integer ``con_mode`` to sysfs without following symlinks."""
    return _write_text_no_symlink(con_mode_path, f"{int(mode)}\n")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Optional[str]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    parent = os.path.dirname(os.path.abspath(p_str))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".prima_probe_tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p_str)
    except OSError as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def _parse_adb_usb_devices(stdout: str) -> List[str]:
    """Return list of USB-connected ADB device serials from ``adb devices -l`` output."""
    usb_serials: List[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        serial = parts[0]
        if _TCP_SERIAL_RE.match(serial):
            # Wireless ADB over TCP/IP drops when wlan0 enters monitor mode.
            continue
        if any(tok.startswith("usb:") for tok in parts[2:]):
            usb_serials.append(serial)
    return usb_serials


def _detect_wireless_tcp_adb(
    env: Mapping[str, str],
    command_runner: CommandRunner,
) -> Optional[Dict[str, Any]]:
    """Detect wireless TCP ADB via ``ANDROID_SERIAL`` or ``service.adb.tcp.port``."""
    android_serial = env.get("ANDROID_SERIAL", "").strip()
    if android_serial and _TCP_SERIAL_RE.match(android_serial):
        return {
            "tcp_adb_detected": True,
            "tcp_adb_source": "android_serial",
            "android_serial": android_serial,
        }

    tcp_port_res = command_runner(["getprop", "service.adb.tcp.port"], 3.0)
    if tcp_port_res.returncode == 0 and not tcp_port_res.timed_out:
        raw_port = tcp_port_res.stdout.strip()
        if raw_port:
            try:
                port_val = int(raw_port, 10)
            except ValueError:
                port_val = 0
            if port_val > 0:
                return {
                    "tcp_adb_detected": True,
                    "tcp_adb_source": "service.adb.tcp.port",
                    "adb_tcp_port": port_val,
                }
    return None


def check_transport_safety(
    *,
    env: Mapping[str, str],
    usb_state_path: Path = Path(DEFAULT_USB_STATE_PATH),
    usb_functions_path: Path = Path(DEFAULT_USB_FUNCTIONS_PATH),
    command_runner: CommandRunner = default_command_runner,
) -> Dict[str, Any]:
    """Verify session is NOT over Wi-Fi SSH or wireless TCP ADB and USB ADB is active."""
    ssh_vars_present = [var for var in _SSH_ENV_VARS if env.get(var, "").strip()]
    if ssh_vars_present:
        return {
            "safe": False,
            "ssh_detected": True,
            "ssh_env_vars": ssh_vars_present,
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "reason": REASON_WIFI_TRANSPORT_REFUSED,
        }

    tcp_adb_info = _detect_wireless_tcp_adb(env, command_runner)
    if tcp_adb_info is not None:
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "reason": REASON_WIFI_TRANSPORT_REFUSED,
            **tcp_adb_info,
        }

    # Method 1: On-device Android USB gadget sysfs state + functions
    state_raw, state_err = _read_text_no_symlink(usb_state_path)
    if state_err is None and state_raw is not None:
        state_val = state_raw.strip().upper()
        func_raw, func_err = _read_text_no_symlink(usb_functions_path)
        functions = (
            [tok.strip().lower() for tok in func_raw.strip().split(",") if tok.strip()]
            if func_err is None and func_raw is not None
            else []
        )
        if state_val == "CONFIGURED" and func_err is None and "adb" in functions:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "sysfs_android_usb",
                "usb_state": state_val,
                "usb_functions": functions,
                "usb_adb_devices": [],
                "reason": "OK",
            }

    # Method 2: Host-side or local `adb devices -l` with explicit usb: transport
    adb_res = command_runner(["adb", "devices", "-l"], 5.0)
    if adb_res.returncode == 0 and not adb_res.timed_out:
        usb_serials = _parse_adb_usb_devices(adb_res.stdout)
        if usb_serials:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "adb_devices_usb",
                "usb_adb_devices": usb_serials,
                "reason": "OK",
            }

    # Method 3: Android property `getprop sys.usb.state`
    prop_res = command_runner(["getprop", "sys.usb.state"], 3.0)
    if prop_res.returncode == 0 and not prop_res.timed_out:
        props = [tok.strip().lower() for tok in prop_res.stdout.strip().split(",") if tok.strip()]
        if "adb" in props:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "getprop_sys_usb_state",
                "usb_functions": props,
                "usb_adb_devices": [],
                "reason": "OK",
            }

    return {
        "safe": False,
        "ssh_detected": False,
        "ssh_env_vars": [],
        "usb_adb_verified": False,
        "verification_method": None,
        "usb_adb_devices": [],
        "reason": REASON_USB_ADB_UNVERIFIED,
    }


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
) -> Tuple[Optional[int], Optional[str]]:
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


def _capture_with_af_packet(
    interface: str,
    duration_s: float,
    max_frames: int,
    *,
    sys_net_root: Path = DEFAULT_SYS_NET_ROOT,
) -> Tuple[Optional[int], Optional[str]]:
    if not hasattr(socket, "AF_PACKET"):
        return None, "AF_PACKET_UNSUPPORTED"

    iface_type_path = Path(sys_net_root) / interface / "type"
    type_raw, type_err = _read_text_no_symlink(iface_type_path)
    if type_err is not None or type_raw is None:
        return None, f"AF_PACKET_IFACE_TYPE_ERROR:{type_err}"
    try:
        iface_type = int(type_raw.strip(), 0)
    except ValueError:
        return None, f"AF_PACKET_IFACE_TYPE_INVALID:{type_raw.strip()!r}"
    if iface_type != ARPHRD_IEEE80211_RADIOTAP:
        return (
            None,
            f"AF_PACKET_NOT_RADIOTAP:type={iface_type}:expected={ARPHRD_IEEE80211_RADIOTAP}",
        )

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
            readable, _, _ = select.select([sock], [], [], min(remaining, 0.25))
            if not readable:
                continue
            pkt = sock.recv(65535)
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
    command_runner: CommandRunner = default_command_runner,
    which_fn: WhichFn = shutil.which,
    capture_fn: Optional[CaptureFn] = None,
    lock_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
    history_path: Optional[Path] = None,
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
        else lab_runtime_path(LAB_MODULE_NAME, f"{PROBE_NAME}.lock", env=source_env)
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
        for candidate in (con_mode_path, usb_state_path, usb_functions_path, resolved_report):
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

        # Execute mode: toggle con_mode=4, capture, and ALWAYS restore con_mode=0
        failures: List[str] = []
        con_mode_during: Optional[int] = None
        con_mode_after: Optional[int] = None
        radiotap_frames_observed: Optional[int] = None
        wifi_recovered: bool = False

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

        try:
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
                    up_res = command_runner(["ip", "link", "set", interface, "up"], 5.0)
                    if up_res.returncode != 0:
                        failures.append(f"IFACE_UP_MONITOR_FAILED:rc={up_res.returncode}")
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
                            )
                        elif capture_tools["af_packet_supported"]:
                            frames, cap_err = _capture_with_af_packet(
                                interface,
                                bounded_duration,
                                max_frames,
                                sys_net_root=sys_net_root,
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
        except Exception as exc:  # noqa: BLE001 - must always restore con_mode=0
            failures.append(f"CAPTURE_EXCEPTION:{type(exc).__name__}:{exc}")
        finally:
            restore_write_err = write_con_mode(con_mode_path, STA_CON_MODE)
            if restore_write_err is not None:
                failures.append(f"RESTORE_CON_MODE_WRITE_ERROR:{restore_write_err}")

            restore_up_res = command_runner(["ip", "link", "set", interface, "up"], 5.0)
            if restore_up_res.returncode != 0:
                failures.append(f"RESTORE_IFACE_UP_FAILED:rc={restore_up_res.returncode}")

            con_mode_after, after_err = read_con_mode(con_mode_path)
            if after_err is not None:
                failures.append(f"RESTORE_CON_MODE_READBACK_ERROR:{after_err}")
            elif con_mode_after != STA_CON_MODE:
                failures.append(f"RESTORE_CON_MODE_MISMATCH:got={con_mode_after}")

            wifi_recovered = (
                restore_write_err is None
                and con_mode_after == STA_CON_MODE
                and restore_up_res.returncode == 0
            )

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
