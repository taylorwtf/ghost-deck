"""Stage 2 (boot-mainline) and Stage 3 (verify-rollback) verification runners.

Guardrails:
- READ-ONLY HOST INSPECTION: Only strictly allowlisted read-only ``adb``
  subcommands (``devices``, ``shell uname -r``, ``shell dmesg``, ``shell ps -A``,
  ``shell ls -la /dev/diag``, ``shell ss -tln``, ``shell netstat -tln``,
  ``shell cat /proc/net/tcp``, ``shell cat /proc/net/tcp6``,
  ``shell getprop ro.lineage.version``, ``shell getprop ro.build.display.id``)
  are permitted. All flash, erase, write, reboot, push, install, and shell
  metacharacter tokens are rejected.
- ZERO-MOCK: Never fabricates ``uname -r``, ``dmesg``, or LineageOS health
  signals. Returns explicit ``STANDBY_*`` reason codes whenever ``adb``,
  serial console transport, or attached devices are absent.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import (
    FAIL_ADB_ERROR,
    FAIL_FORBIDDEN_COMMAND,
    FAIL_ROLLBACK_UNHEALTHY,
    STANDBY_ADB_MISSING,
    STANDBY_NO_ADB_DEVICE,
    STANDBY_SERIAL_MISSING,
    STANDBY_TRANSPORT_MISSING,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)
from .ram_boot import run_ram_boot

MAINLINE_DMESG_SIGNALS: Tuple[str, ...] = ("pm8953", "goodix", "msm", "wcn36xx")

# Strictly allowlisted read-only adb shell commands.
ALLOWED_ADB_SHELL_COMMANDS: frozenset[Tuple[str, ...]] = frozenset(
    {
        ("uname", "-r"),
        ("dmesg",),
        ("ps", "-A"),
        ("ls", "-la", "/dev/diag"),
        ("ss", "-tln"),
        ("netstat", "-tln"),
        ("cat", "/proc/net/tcp"),
        ("cat", "/proc/net/tcp6"),
        ("getprop", "ro.lineage.version"),
        ("getprop", "ro.build.display.id"),
    }
)

FORBIDDEN_ADB_TOKENS: frozenset[str] = frozenset(
    {
        "flash",
        "erase",
        "format",
        "reboot",
        "push",
        "install",
        "uninstall",
        "sideload",
        "root",
        "unroot",
        "remount",
        "disable-verity",
        "enable-verity",
        "su",
        "dd",
        "rm",
        "mv",
        "cp",
        "chmod",
        "chown",
        "mount",
        "umount",
        "setprop",
        "kill",
        "pkill",
        "stop",
        "start",
        "sync",
        "misc",
    }
)

_SHELL_META_RE = re.compile(r"[;&|`$<>]")
_LINUX_BANNER_RE = re.compile(r"Linux version\s+([^\s]+)")
_PORT_8400_TCP_HEX = ":20D0"
_MAX_SERIAL_CAPTURE_BYTES = 512 * 1024


class ForbiddenAdbCommandError(ValueError):
    """Raised when an adb invocation attempts non-read-only or forbidden operations."""


def validate_adb_argv(argv: Sequence[str]) -> Tuple[bool, str]:
    """Validate an ``adb`` argv list to enforce strictly read-only inspection."""
    if not argv or len(argv) < 2:
        return False, "adb command must include binary and subcommand"

    args = [str(a) for a in argv[1:]]

    for tok in args:
        low = tok.strip().lower()
        if low in FORBIDDEN_ADB_TOKENS:
            return False, f"Forbidden non-read-only adb token rejected: {tok!r}"
        if _SHELL_META_RE.search(tok):
            return False, f"Shell metacharacter rejected in adb argument: {tok!r}"

    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        flag = args[idx]
        if flag == "-s":
            if idx + 1 >= len(args) or not args[idx + 1].strip():
                return False, "Flag -s requires a non-empty device serial"
            idx += 2
            continue
        return False, f"Unsupported or unsafe adb flag rejected: {flag!r}"

    if idx >= len(args):
        return False, "Missing adb subcommand"

    subcmd = args[idx].strip().lower()
    tail = args[idx + 1 :]

    if subcmd == "devices":
        if tail and tail != ["-l"]:
            return False, f"Unexpected arguments for 'adb devices': {tail!r}"
        return True, "OK"

    if subcmd == "shell":
        if not tail:
            return False, "'adb shell' requires an explicit allowlisted read-only command"
        shell_tokens: List[str] = []
        for part in tail:
            for tok in part.strip().split():
                if tok.lower() in FORBIDDEN_ADB_TOKENS:
                    return False, f"Forbidden shell token rejected: {tok!r}"
                shell_tokens.append(tok)
        if tuple(shell_tokens) not in ALLOWED_ADB_SHELL_COMMANDS:
            return (
                False,
                f"adb shell command not in read-only allowlist: {' '.join(shell_tokens)!r}",
            )
        return True, "OK"

    return False, f"adb subcommand not in read-only allowlist: {args[idx]!r}"


def _resolve_binary(binary: str) -> Optional[str]:
    if os.sep not in binary:
        return shutil.which(binary)
    return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None


def detect_adb_devices(
    *,
    serial: Optional[str] = None,
    adb_bin: str = "adb",
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Detect attached online ``adb`` devices without modifying device state."""
    target_serial = serial.strip() if serial and serial.strip() else None
    resolved_bin = _resolve_binary(adb_bin)
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_ADB_MISSING,
            "adb_bin": None,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"adb binary not found in PATH: {adb_bin}",
        }

    argv = [resolved_bin, "devices"]
    ok, msg = validate_adb_argv(argv)
    if not ok:  # pragma: no cover - defensive guard
        raise ForbiddenAdbCommandError(msg)

    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_ADB_DEVICE,
            "adb_bin": resolved_bin,
            "devices": [],
            "requested_serial": target_serial,
            "detail": f"adb devices check failed: {exc}",
        }

    devices: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("list of devices"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[1].lower() == "device":
            devices.append({"serial": parts[0], "state": parts[1]})

    if target_serial is not None:
        matched = [dev for dev in devices if dev["serial"] == target_serial]
        if not matched:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_NO_ADB_DEVICE,
                "adb_bin": resolved_bin,
                "devices": devices,
                "requested_serial": target_serial,
                "detail": (
                    f"Requested adb device serial {target_serial!r} not detected "
                    f"(found {len(devices)} attached online adb device(s))"
                ),
            }
        return {
            "status": STATUS_OK,
            "reason": "OK",
            "adb_bin": resolved_bin,
            "devices": matched,
            "requested_serial": target_serial,
            "detail": f"Detected target adb device {target_serial!r}",
        }

    if not devices:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_ADB_DEVICE,
            "adb_bin": resolved_bin,
            "devices": [],
            "requested_serial": None,
            "detail": "No online device detected via adb",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "adb_bin": resolved_bin,
        "devices": devices,
        "requested_serial": None,
        "detail": f"Detected {len(devices)} online adb device(s)",
    }


def _run_adb_shell(
    adb_bin: str,
    shell_args: Sequence[str],
    *,
    serial: Optional[str] = None,
    timeout_s: float = 10.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[Optional[subprocess.CompletedProcess[str]], Optional[str]]:
    argv: List[str] = [adb_bin]
    if serial and serial.strip():
        argv.extend(["-s", serial.strip()])
    argv.append("shell")
    argv.extend(str(a) for a in shell_args)

    ok, reason = validate_adb_argv(argv)
    if not ok:
        raise ForbiddenAdbCommandError(reason)

    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc, None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)


def scan_mainline_dmesg(
    dmesg_text: str,
    *,
    signals: Sequence[str] = MAINLINE_DMESG_SIGNALS,
    max_lines_per_signal: int = 20,
    max_line_chars: int = 240,
) -> Dict[str, Any]:
    """Scan captured ``dmesg`` text for required driver probe lines without fabricating signals."""
    lines = (dmesg_text or "").splitlines()
    per_signal: Dict[str, Dict[str, Any]] = {}
    present_signals: List[str] = []
    missing_signals: List[str] = []

    for sig in signals:
        token = str(sig).strip().lower()
        if not token:
            continue
        matched: List[str] = []
        total_matches = 0
        for raw_line in lines:
            if token in raw_line.lower():
                total_matches += 1
                if len(matched) < max_lines_per_signal:
                    matched.append(raw_line.strip()[:max_line_chars])
        is_present = total_matches > 0
        per_signal[token] = {
            "present": is_present,
            "match_count": total_matches,
            "sample_lines": matched,
        }
        if is_present:
            present_signals.append(token)
        else:
            missing_signals.append(token)

    return {
        "total_lines": len(lines),
        "signals": per_signal,
        "present_signals": present_signals,
        "missing_signals": missing_signals,
        "all_signals_present": len(missing_signals) == 0 and len(present_signals) > 0,
    }


def _read_serial_console_stdlib(
    serial_device: str,
    *,
    timeout_s: float = 10.0,
    max_bytes: int = _MAX_SERIAL_CAPTURE_BYTES,
) -> str:
    """Read bounded text from a host serial device node using Python stdlib only."""
    fd = os.open(serial_device, os.O_RDONLY | os.O_NONBLOCK)
    chunks: List[bytes] = []
    total = 0
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    try:
        while total < max_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            readable, _, _ = select.select([fd], [], [], min(remaining, 0.25))
            if not readable:
                continue
            data = os.read(fd, min(4096, max_bytes - total))
            if not data:
                break
            chunks.append(data)
            total += len(data)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _capture_mainline_via_serial(
    serial_device: Optional[str],
    *,
    timeout_s: float = 10.0,
    serial_reader: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    if serial_reader is None:
        if not serial_device or not str(serial_device).strip():
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_SERIAL_MISSING,
                "transport": "serial",
                "uname_r": None,
                "dmesg_text": None,
                "detail": "No serial console device path provided (ZERO-MOCK: no synthetic logs).",
            }
        if not os.path.exists(serial_device):
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_SERIAL_MISSING,
                "transport": "serial",
                "serial_device": serial_device,
                "uname_r": None,
                "dmesg_text": None,
                "detail": f"Serial console device not found: {serial_device}",
            }
        try:
            raw = _read_serial_console_stdlib(serial_device, timeout_s=timeout_s)
        except OSError as exc:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_SERIAL_MISSING,
                "transport": "serial",
                "serial_device": serial_device,
                "uname_r": None,
                "dmesg_text": None,
                "detail": f"Unable to read serial console {serial_device}: {exc}",
            }
    else:
        if not serial_device or not str(serial_device).strip():
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_SERIAL_MISSING,
                "transport": "serial",
                "uname_r": None,
                "dmesg_text": None,
                "detail": "No serial console device path provided.",
            }
        try:
            raw = serial_reader(serial_device, timeout_s=timeout_s)
        except OSError as exc:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_SERIAL_MISSING,
                "transport": "serial",
                "serial_device": serial_device,
                "uname_r": None,
                "dmesg_text": None,
                "detail": f"Serial console reader failed on {serial_device}: {exc}",
            }

    uname_r: Optional[str] = None
    dmesg_text = ""
    if isinstance(raw, dict):
        uname_r = str(raw.get("uname_r", "")).strip() or None
        dmesg_text = str(raw.get("dmesg", "") or "")
    elif isinstance(raw, str):
        dmesg_text = raw
        match = _LINUX_BANNER_RE.search(raw)
        if match:
            uname_r = match.group(1).strip()

    if not dmesg_text.strip() and not uname_r:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_SERIAL_MISSING,
            "transport": "serial",
            "serial_device": serial_device,
            "uname_r": None,
            "dmesg_text": None,
            "detail": (
                f"No kernel output captured from serial console {serial_device} "
                "(ZERO-MOCK: no synthetic logs generated)."
            ),
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "transport": "serial",
        "serial_device": serial_device,
        "uname_r": uname_r,
        "dmesg_text": dmesg_text,
        "detail": f"Captured kernel console log from {serial_device}",
    }


def _capture_mainline_via_adb(
    *,
    serial: Optional[str] = None,
    adb_bin: str = "adb",
    poll_attempts: int = 5,
    poll_interval_s: float = 1.0,
    timeout_s: float = 15.0,
    runner: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    attempts = max(1, int(poll_attempts))
    interval = max(0.0, float(poll_interval_s))
    sleeper = time.sleep if sleep_fn is None else sleep_fn

    resolved_adb: Optional[str] = None
    last_dev_res: Dict[str, Any] = {}
    for attempt in range(attempts):
        dev_res = detect_adb_devices(
            serial=serial,
            adb_bin=adb_bin,
            timeout_s=min(timeout_s, 10.0),
            runner=runner,
        )
        last_dev_res = dev_res
        if dev_res["reason"] == STANDBY_ADB_MISSING:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_ADB_MISSING,
                "transport": "adb",
                "uname_r": None,
                "dmesg_text": None,
                "detail": dev_res["detail"],
            }
        if dev_res["status"] == STATUS_OK:
            resolved_adb = dev_res["adb_bin"]
            break
        if attempt + 1 < attempts and interval > 0:
            sleeper(interval)

    if not resolved_adb:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_ADB_DEVICE,
            "transport": "adb",
            "devices": last_dev_res.get("devices", []),
            "uname_r": None,
            "dmesg_text": None,
            "detail": last_dev_res.get("detail", "No online adb device detected"),
        }

    uname_proc, uname_err = _run_adb_shell(
        resolved_adb,
        ("uname", "-r"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    if uname_err or uname_proc is None or uname_proc.returncode != 0:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_ADB_ERROR,
            "transport": "adb",
            "uname_r": None,
            "dmesg_text": None,
            "detail": (
                f"adb shell uname -r failed: "
                f"{uname_err or (uname_proc.stderr if uname_proc else 'unknown error')}"
            ),
        }

    dmesg_proc, dmesg_err = _run_adb_shell(
        resolved_adb,
        ("dmesg",),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    if dmesg_err or dmesg_proc is None or dmesg_proc.returncode != 0:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_ADB_ERROR,
            "transport": "adb",
            "uname_r": (uname_proc.stdout or "").strip() or None,
            "dmesg_text": None,
            "detail": (
                f"adb shell dmesg failed: "
                f"{dmesg_err or (dmesg_proc.stderr if dmesg_proc else 'unknown error')}"
            ),
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "transport": "adb",
        "adb_bin": resolved_adb,
        "uname_r": (uname_proc.stdout or "").strip() or None,
        "dmesg_text": dmesg_proc.stdout or "",
        "detail": "Captured uname -r and dmesg via read-only adb",
    }


def run_boot_mainline(
    *,
    image_path: Optional[Union[str, Path]] = None,
    expected_sha256: Optional[str] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    adb_bin: str = "adb",
    serial_device: Optional[str] = None,
    transport: str = "auto",
    dry_run: bool = False,
    timeout_s: float = 30.0,
    poll_attempts: int = 5,
    poll_interval_s: float = 1.0,
    runner: Optional[Callable[..., Any]] = None,
    serial_reader: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Stage 2: Verify SHA-256, RAM-boot Linux 7.3.0, and capture ``uname -r`` + ``dmesg``."""
    selected_transport = (transport or "auto").strip().lower()
    if selected_transport not in ("auto", "adb", "serial"):
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FORBIDDEN_COMMAND,
            "executed": False,
            "transport": selected_transport,
            "uname_r": None,
            "dmesg_scan": None,
            "detail": f"Unsupported Stage 2 capture transport: {transport!r}",
        }

    boot_res = run_ram_boot(
        image_path=image_path,
        expected_sha256=expected_sha256,
        manifest_path=manifest_path,
        serial=serial,
        fastboot_bin=fastboot_bin,
        dry_run=dry_run,
        timeout_s=timeout_s,
        verify_banner=False,
        runner=runner,
        sleep_fn=sleep_fn,
    )
    if dry_run or boot_res["status"] != STATUS_OK:
        return {
            "status": boot_res["status"],
            "reason": boot_res["reason"],
            "executed": boot_res.get("executed", False),
            "transport": selected_transport,
            "boot": boot_res,
            "uname_r": None,
            "dmesg_scan": None,
            "detail": boot_res["detail"],
        }

    capture_res: Dict[str, Any]
    if selected_transport == "serial":
        capture_res = _capture_mainline_via_serial(
            serial_device,
            timeout_s=min(timeout_s, 15.0),
            serial_reader=serial_reader,
        )
    elif selected_transport == "adb":
        capture_res = _capture_mainline_via_adb(
            serial=serial,
            adb_bin=adb_bin,
            poll_attempts=poll_attempts,
            poll_interval_s=poll_interval_s,
            timeout_s=min(timeout_s, 15.0),
            runner=runner,
            sleep_fn=sleep_fn,
        )
    else:
        capture_res = _capture_mainline_via_adb(
            serial=serial,
            adb_bin=adb_bin,
            poll_attempts=poll_attempts,
            poll_interval_s=poll_interval_s,
            timeout_s=min(timeout_s, 15.0),
            runner=runner,
            sleep_fn=sleep_fn,
        )
        if capture_res["status"] == STATUS_STANDBY and (serial_device or serial_reader is not None):
            capture_res = _capture_mainline_via_serial(
                serial_device,
                timeout_s=min(timeout_s, 15.0),
                serial_reader=serial_reader,
            )
        elif capture_res["status"] == STATUS_STANDBY and capture_res["reason"] == STANDBY_ADB_MISSING:
            capture_res = dict(capture_res)
            capture_res["reason"] = STANDBY_TRANSPORT_MISSING
            capture_res["detail"] = (
                "Neither adb binary nor serial console device is available for Stage 2 "
                "log capture (ZERO-MOCK: no synthetic uname/dmesg generated)."
            )

    if capture_res["status"] != STATUS_OK:
        return {
            "status": capture_res["status"],
            "reason": capture_res["reason"],
            "executed": True,
            "transport": capture_res.get("transport", selected_transport),
            "boot": boot_res,
            "uname_r": capture_res.get("uname_r"),
            "dmesg_scan": None,
            "detail": capture_res["detail"],
        }

    uname_r = capture_res.get("uname_r")
    dmesg_text = capture_res.get("dmesg_text") or ""
    dmesg_scan = scan_mainline_dmesg(dmesg_text)
    all_signals = bool(dmesg_scan["all_signals_present"])
    is_mainline_7_3 = bool(uname_r and uname_r.startswith("7.3"))

    reason = (
        "MAINLINE_LOGS_CAPTURED"
        if (uname_r and all_signals)
        else "MAINLINE_LOGS_CAPTURED_PARTIAL"
    )
    return {
        "status": STATUS_OK,
        "reason": reason,
        "executed": True,
        "transport": capture_res.get("transport", selected_transport),
        "boot": boot_res,
        "uname_r": uname_r,
        "is_mainline_7_3": is_mainline_7_3,
        "dmesg_scan": dmesg_scan,
        "detail": (
            f"Captured mainline kernel release={uname_r!r} via {capture_res.get('transport')} "
            f"(signals present: {dmesg_scan['present_signals']}, "
            f"missing: {dmesg_scan['missing_signals']})"
        ),
    }


def _check_port_8400_listening(
    adb_bin: str,
    *,
    serial: Optional[str] = None,
    timeout_s: float = 10.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    proc, err = _run_adb_shell(
        adb_bin,
        ("ss", "-tln"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    if err is None and proc is not None and proc.returncode == 0:
        out = (proc.stdout or "").strip()
        if ":8400" in out:
            matched_lines = [ln.strip()[:200] for ln in out.splitlines() if ":8400" in ln]
            return {
                "healthy": True,
                "source": "ss -tln",
                "matched_lines": matched_lines[:5],
            }
        # ss succeeded cleanly and :8400 is not listed
        return {
            "healthy": False,
            "source": "ss -tln",
            "matched_lines": [],
            "detail": "Port :8400 not found in 'ss -tln' output",
        }

    # Read-only fallback via /proc/net/tcp when ss is unavailable on device
    tcp_proc, tcp_err = _run_adb_shell(
        adb_bin,
        ("cat", "/proc/net/tcp"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    if tcp_err is None and tcp_proc is not None and tcp_proc.returncode == 0:
        tcp_out = (tcp_proc.stdout or "").strip()
        matched_tcp: List[str] = []
        for ln in tcp_out.splitlines():
            parts = ln.split()
            if len(parts) >= 4 and parts[1].upper().endswith(_PORT_8400_TCP_HEX) and parts[3] == "0A":
                matched_tcp.append(ln.strip()[:200])
        return {
            "healthy": len(matched_tcp) > 0,
            "source": "/proc/net/tcp",
            "matched_lines": matched_tcp[:5],
            "detail": "Port :8400 listening" if matched_tcp else "Port :8400 not listening in /proc/net/tcp",
        }

    return {
        "healthy": False,
        "source": "ss -tln",
        "matched_lines": [],
        "detail": f"Unable to inspect listening sockets: {err or tcp_err or 'command failed'}",
    }


def run_verify_rollback(
    *,
    serial: Optional[str] = None,
    adb_bin: str = "adb",
    timeout_s: float = 15.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Stage 3: Verify cold-reboot recovery to LineageOS 18.1 via read-only ``adb`` checks."""
    dev_res = detect_adb_devices(
        serial=serial,
        adb_bin=adb_bin,
        timeout_s=min(timeout_s, 10.0),
        runner=runner,
    )
    if dev_res["status"] != STATUS_OK:
        return {
            "status": dev_res["status"],
            "reason": dev_res["reason"],
            "verified": False,
            "devices": dev_res.get("devices", []),
            "checks": {},
            "failed_checks": [],
            "detail": dev_res["detail"],
        }

    resolved_adb = dev_res["adb_bin"]

    # 1. uname -r (LineageOS 18.1 downstream 3.18 kernel)
    uname_proc, uname_err = _run_adb_shell(
        resolved_adb,
        ("uname", "-r"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    uname_val = (uname_proc.stdout or "").strip() if uname_proc and uname_proc.returncode == 0 else ""
    uname_ok = bool(
        uname_val
        and ("3.18" in uname_val or "lineageos" in uname_val.lower())
        and not uname_val.startswith("7.3")
    )

    # 2. deck_watchdog.sh process running
    ps_proc, ps_err = _run_adb_shell(
        resolved_adb,
        ("ps", "-A"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    ps_out = (ps_proc.stdout or "") if ps_proc and ps_proc.returncode == 0 else ""
    watchdog_lines = [ln.strip()[:200] for ln in ps_out.splitlines() if "deck_watchdog.sh" in ln]
    watchdog_ok = len(watchdog_lines) > 0

    # 3. /dev/diag present
    diag_proc, diag_err = _run_adb_shell(
        resolved_adb,
        ("ls", "-la", "/dev/diag"),
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )
    diag_out = (diag_proc.stdout or "").strip() if diag_proc else ""
    diag_ok = bool(
        diag_err is None
        and diag_proc is not None
        and diag_proc.returncode == 0
        and "/dev/diag" in diag_out
        and "no such file" not in diag_out.lower()
    )

    # 4. :8400 listener healthy
    port_res = _check_port_8400_listening(
        resolved_adb,
        serial=serial,
        timeout_s=timeout_s,
        runner=runner,
    )

    checks: Dict[str, Dict[str, Any]] = {
        "uname_r": {
            "healthy": uname_ok,
            "value": uname_val or None,
            "error": uname_err,
        },
        "deck_watchdog": {
            "healthy": watchdog_ok,
            "matched_lines": watchdog_lines[:5],
            "error": ps_err,
        },
        "dev_diag": {
            "healthy": diag_ok,
            "output": diag_out[:200] if diag_out else None,
            "error": diag_err,
        },
        "port_8400": port_res,
    }

    failed_checks = [name for name, info in checks.items() if not info.get("healthy")]
    all_healthy = len(failed_checks) == 0

    return {
        "status": STATUS_OK if all_healthy else STATUS_FAIL,
        "reason": "ROLLBACK_VERIFIED" if all_healthy else FAIL_ROLLBACK_UNHEALTHY,
        "verified": all_healthy,
        "adb_bin": resolved_adb,
        "devices": dev_res.get("devices", []),
        "checks": checks,
        "failed_checks": failed_checks,
        "detail": (
            "LineageOS 18.1 rollback verified: uname -r, deck_watchdog.sh, /dev/diag, and :8400 are healthy."
            if all_healthy
            else f"LineageOS 18.1 rollback verification failed checks: {', '.join(failed_checks)}"
        ),
    }
