#!/usr/bin/env python3
"""Isolated opt-in lab runner for untethered Qualcomm DIAG capture via vendored adb_bridge.

This spike lives under ``deck/lab/`` and does NOT modify or disturb production
``deck/lte/lte_watch.py``, ``deck/rf_collector.py``, ``deck/deck_watchdog.sh``,
``deck/deck_supervisor.py``, or the ``:8400`` deck server.

Operating rules:
- ZERO-MOCK: Every value is measured or explicitly reported ``STANDBY``. Zero synthetic frames.
- OFFLINE-FIRST: No external network calls. Loopback-only QCSuper TCP connection.
- SELF-HEALING: Non-blocking exclusive lockfile, active ``lte_watch.py`` contention guard,
  50 MB ring cap, and clean child process-group teardown on ``SIGTERM`` / ``SIGINT``.

Unverified hardware assumptions (until an operator runs this probe on-device during a
scheduled ``lte_watch.py`` maintenance window with the USB cable physically unplugged):
1. Live ``/dev/diag`` mode switching via ``DIAG_IOCTL_SWITCH_LOGGING`` (``MEMORY_DEVICE_MODE``)
   and ``libdiag.so`` fallback inside the vendored ARM64 ``adb_bridge`` binary on TB-X704V.
2. Read-only ``efs_shell.py`` inspection (``device_info``, ``ls``) over the ``adb_bridge`` TCP
   socket without USB DIAG tethering.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    from deck.lab.gates import (
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from deck.lab.runtime import (
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        measure_pipeline_rss_mb,
        release_exclusive_lock,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from deck.lab.soak import (
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        read_mem_available_mb,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from gates import (  # type: ignore
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from runtime import (  # type: ignore
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        measure_pipeline_rss_mb,
        release_exclusive_lock,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from soak import (  # type: ignore
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        read_mem_available_mb,
    )

# Default paths and constants matching the TB-X704V Ghost Deck layout.
ENV_OPT_IN = "DECK_LAB_STANDALONE_DIAG"
DEFAULT_DIAG_PATH = "/dev/diag"
DEFAULT_LOCKFILE = str(lab_runtime_path("standalone_diag_probe", "diag_lab.lock"))
DEFAULT_REPORT_PATH = str(lab_runtime_path("standalone_diag_probe", "diag_lab_report.json"))
DEFAULT_SOAK_REPORT_PATH = str(lab_runtime_path("standalone_diag_probe", "latest_soak.json"))
DEFAULT_OUT_DIR = lab_runtime_dir("standalone_diag_probe")
DEFAULT_BRIDGE_DST = "/data/adb/edge-core/run/adb_bridge_lab"

_EIO_EINVAL_RE = re.compile(
    r"(\bEIO\b|\bEINVAL\b|Input/output error|Invalid argument|\berrno\s*[=:]?\s*(?:5|22)\b)",
    re.IGNORECASE,
)
LAB_PROC_PATTERNS: Tuple[str, ...] = (
    "standalone_diag_probe",
    "adb_bridge",
    "qcsuper",
)


def is_eio_einval_line(line: str) -> bool:
    """Return True if a log line indicates an ``EIO`` or ``EINVAL`` error."""
    return bool(_EIO_EINVAL_RE.search(line))


def scan_log_file_eio_einval(path: str, max_samples: int = 50) -> Tuple[int, List[str]]:
    """Scan a log file for ``EIO`` / ``EINVAL`` error lines and return ``(count, excerpts)``."""
    count = 0
    excerpts: List[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if line and is_eio_einval_line(line):
                    count += 1
                    if len(excerpts) < max_samples:
                        excerpts.append(line[:256])
    except OSError:
        pass
    return count, excerpts
DEFAULT_RING_DIR = str(lab_runtime_path("standalone_diag_probe", "ring"))
DEFAULT_RING_CAP_BYTES = 50 * 1024 * 1024  # 50 MB hard cap
DEFAULT_TCP_HOST = "127.0.0.1"
DEFAULT_TCP_PORT = 43555
DEFAULT_BRIDGE_READY_BANNER = "Connection to Diag established"
DEFAULT_CAPTURE_SECONDS = 30
DEFAULT_BRIDGE_READY_TIMEOUT = 10.0
DEFAULT_INFO_TIMEOUT = 15.0
DEFAULT_EFS_TIMEOUT = 15.0

# Qualcomm DLF log codes (aligned with deck/lte_decode.py).
LOG_LTE_RRC_OTA = 0xB0C0
LOG_PHY_SERVING_RSSI = 0xB112
PHY_RSSI_OFFSET = 17  # signed int8 antenna RX level in dBm (-140..-20)
PHY_RSSI_MIN_DBM = -140
PHY_RSSI_MAX_DBM = -20

# Strict allowlist/denylist for optional EFS2 shell probing.
READONLY_EFS_COMMANDS = frozenset({"ls", "device_info", "stat", "cat"})
FORBIDDEN_EFS_COMMANDS = frozenset({"put", "rm", "chmod", "mkdir", "mv", "ln"})

# Explicitly recorded unverified hardware assumptions until on-device maintenance window run.
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Live /dev/diag mode switching via DIAG_IOCTL_SWITCH_LOGGING (MEMORY_DEVICE_MODE) "
    "and libdiag.so fallback in vendored ARM64 adb_bridge is unverified on-device until "
    "an operator runs this probe during a scheduled lte_watch.py maintenance window with "
    "USB physically unplugged.",
    "Read-only QCSuper efs_shell.py commands (device_info, ls) over adb_bridge TCP "
    "127.0.0.1:43555 are unverified on-device until an operator executes --efs-probe "
    "during the maintenance window.",
)

# Android NDK rebuild command for the patched loopback-only adb_bridge binary
# (see deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge/Makefile).
ADB_BRIDGE_NDK_REBUILD_CMD = (
    "make -C deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge "
    "CC=<android-ndk>/toolchains/llvm/prebuilt/linux-x86_64/bin/"
    "aarch64-linux-android21-clang"
)

# Graduation criteria required before modifying production lte_watch.py / rf_collector.py.
GRADUATION_CRITERIA: Dict[str, object] = {
    "min_untethered_capture_minutes": 30,
    "max_eio_einval_errors": 0,
    "max_rss_mb": 350,
    # adb_bridge.c:L763 is patched to htonl(INADDR_LOOPBACK); rebuild the vendored
    # ARM64 binary with ADB_BRIDGE_NDK_REBUILD_CMD before production graduation.
    "require_loopback_bind_patch": True,
    "require_cold_reboot_soak_test": True,
    "target_production_files": [
        "deck/lte/lte_watch.py",
        "deck/rf_collector.py",
    ],
}

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_DECK_DIR = os.path.dirname(_THIS_DIR)
DEFAULT_BRIDGE_SRC = os.path.join(
    _DECK_DIR,
    "lte",
    "qcsuper",
    "src",
    "qcsuper",
    "inputs",
    "adb_bridge",
    "adb_bridge",
)
DEFAULT_QCSUPER_SCRIPT = os.path.join(_DECK_DIR, "lte", "qcsuper", "qcsuper.py")


@dataclasses.dataclass
class ProbeConfig:
    diag_path: str = DEFAULT_DIAG_PATH
    lockfile: str = DEFAULT_LOCKFILE
    report_path: Optional[str] = DEFAULT_REPORT_PATH
    bridge_src: str = DEFAULT_BRIDGE_SRC
    bridge_dst: str = DEFAULT_BRIDGE_DST
    qcsuper_script: str = DEFAULT_QCSUPER_SCRIPT
    ring_dir: str = DEFAULT_RING_DIR
    ring_cap_bytes: int = DEFAULT_RING_CAP_BYTES
    tcp_host: str = DEFAULT_TCP_HOST
    tcp_port: int = DEFAULT_TCP_PORT
    capture_seconds: float = DEFAULT_CAPTURE_SECONDS
    bridge_ready_timeout: float = DEFAULT_BRIDGE_READY_TIMEOUT
    info_timeout: float = DEFAULT_INFO_TIMEOUT
    efs_timeout: float = DEFAULT_EFS_TIMEOUT
    efs_probe: bool = False
    efs_commands: Tuple[str, ...] = ("device_info", "ls /")
    bridge_cmd_prefix: Tuple[str, ...] = ()
    enable_iptables_guard: bool = True
    proc_root: str = "/proc"
    python_executable: str = sys.executable
    quiet: bool = False
    log_dir: Optional[str] = None
    rss_sample_interval_s: float = 5.0
    cold_reboot_verified: bool = False
    loopback_bind_verified: bool = False


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _base_report(
    status: str,
    reason: str,
    config: ProbeConfig,
) -> Dict[str, object]:
    return {
        "timestamp": _utc_iso(),
        "status": status,
        "reason": reason,
        "synthetic_frames": 0,
        "frames": {
            "rrc_mib_0xb0c0": 0,
            "phy_rssi_0xb112": 0,
            "phy_rssi_dbm_min": None,
            "phy_rssi_dbm_max": None,
        },
        "dms_info": {
            "verified": False,
            "msm8953_present": False,
            "mpss_present": False,
            "raw_excerpt": "",
        },
        "efs_probe": {
            "enabled": config.efs_probe,
            "verified": False,
            "commands": [],
            "output_excerpt": "",
        },
        "ring": {
            "dir": config.ring_dir,
            "cap_bytes": config.ring_cap_bytes,
            "bytes": 0,
            "files": 0,
            "trimmed": 0,
        },
        "exposure_guard": {
            "tcp_port": config.tcp_port,
            "inaddr_any_warning": (
                "adb_bridge.c:L763 is patched to INADDR_LOOPBACK on port 43555; "
                "rebuild the vendored ARM64 binary with the Android NDK before "
                "production graduation."
            ),
            "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
            "iptables_guard_active": False,
        },
        "eio_einval": {
            "count": 0,
            "bridge_count": 0,
            "qcsuper_count": 0,
            "max_allowed": int(GRADUATION_CRITERIA["max_eio_einval_errors"]),  # type: ignore[arg-type]
            "sample_lines": [],
        },
        "rss": {
            "peak_total_rss_mb": 0.0,
            "peak_lab_rss_mb": 0.0,
            "budget_mb": float(GRADUATION_CRITERIA["max_rss_mb"]),  # type: ignore[arg-type]
            "within_budget": True,
            "samples_count": 0,
        },
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        "graduation_criteria": GRADUATION_CRITERIA,
    }


def write_report(report: Dict[str, object], report_path: Optional[str]) -> None:
    if not report_path:
        return
    try:
        _runtime_write_json_atomic(report_path, report)
    except OSError:
        # Best-effort persistence; report is always returned/printed to stdout.
        pass


def is_opt_in_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


def find_diag_conflicts(
    diag_path: str = DEFAULT_DIAG_PATH,
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Tuple[List[int], List[int]]:
    """Inspect ``proc_root`` for active ``lte_watch.py`` processes or ``/dev/diag`` holders.

    Returns ``(lte_watch_pids, diag_holder_pids)``.
    """
    my_pid = os.getpid() if self_pid is None else self_pid
    lte_watch_pids: List[int] = []
    diag_holder_pids: List[int] = []
    target_diag = os.path.realpath(diag_path) if os.path.exists(diag_path) else diag_path

    if not os.path.isdir(proc_root):
        return lte_watch_pids, diag_holder_pids

    for entry in os.listdir(proc_root):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue

        cmdline_path = os.path.join(proc_root, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read()
            argv = [arg.decode("utf-8", "replace") for arg in raw.split(b"\0") if arg]
            if any(
                arg == "lte_watch.py" or arg.endswith("/lte_watch.py")
                for arg in argv
            ):
                lte_watch_pids.append(pid)
        except OSError:
            pass

        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            for fd_name in os.listdir(fd_dir):
                try:
                    link = os.readlink(os.path.join(fd_dir, fd_name))
                except OSError:
                    continue
                if link == diag_path or link == target_diag:
                    diag_holder_pids.append(pid)
                    break
        except OSError:
            pass

    return sorted(set(lte_watch_pids)), sorted(set(diag_holder_pids))


def _ensure_trusted_staging_dir(dst_dir: str) -> None:
    """Create ``dst_dir`` with mode ``0700`` and verify trust of every path component.

    Rejects symlinks, non-directories, owners other than root (0) or ``os.geteuid()``,
    and group- or world-writable directories. A strict ancestor (never ``dst_dir`` itself)
    owned by root with the sticky bit set (such as ``/tmp`` on Linux) is permitted.
    """
    abs_dir = os.path.abspath(dst_dir)
    euid = os.geteuid()
    allowed_uids = {0, euid}

    components: List[str] = []
    cur = abs_dir
    while True:
        components.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    components.reverse()

    last_idx = len(components) - 1
    for idx, component in enumerate(components):
        try:
            st = os.lstat(component)
        except FileNotFoundError:
            try:
                os.mkdir(component, 0o700)
            except FileExistsError:
                pass
            st = os.lstat(component)

        if stat.S_ISLNK(st.st_mode):
            raise PermissionError(
                f"Refusing to stage through symlink directory component: {component}"
            )
        if not stat.S_ISDIR(st.st_mode):
            raise PermissionError(
                f"Staging path component is not a directory: {component}"
            )
        if st.st_uid not in allowed_uids:
            raise PermissionError(
                f"Untrusted staging directory owner (uid={st.st_uid}): {component}"
            )

        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o022:
            is_root_sticky_ancestor = (
                idx < last_idx
                and st.st_uid == 0
                and bool(st.st_mode & stat.S_ISVTX)
            )
            if not is_root_sticky_ancestor:
                raise PermissionError(
                    f"Refusing group/world-writable staging directory "
                    f"(mode={oct(mode)}): {component}"
                )


def _verify_staged_binary(staged_path: str) -> None:
    """Verify via ``os.lstat`` that ``staged_path`` is an owner-only ``0700`` regular file."""
    st = os.lstat(staged_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(
            f"Staged adb_bridge is not a regular file: {staged_path}"
        )
    euid = os.geteuid()
    if st.st_uid != euid:
        raise PermissionError(
            f"Staged adb_bridge owner mismatch (uid={st.st_uid}, expected={euid}): "
            f"{staged_path}"
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o700:
        raise PermissionError(
            f"Staged adb_bridge mode mismatch (mode={oct(mode)}, expected=0o700): "
            f"{staged_path}"
        )


def stage_adb_bridge(src_path: str, dst_path: str) -> str:
    """Copy the vendored ARM64 ``adb_bridge`` binary to ``dst_path`` with mode ``0700``.

    Verifies directory trust across every parent component, refuses symlink destinations,
    sets ``0700`` on the open temp file descriptor via ``os.fchmod``, and atomically
    replaces ``dst_path``.
    """
    if not os.path.isfile(src_path) or os.path.getsize(src_path) == 0:
        raise FileNotFoundError(f"Vendored adb_bridge binary missing or empty: {src_path}")
    if os.path.islink(dst_path):
        raise PermissionError(f"Refusing to overwrite symlink destination: {dst_path}")

    dst_dir = os.path.dirname(os.path.abspath(dst_path))
    _ensure_trusted_staging_dir(dst_dir)

    fd, tmp_path = tempfile.mkstemp(prefix=".adb_bridge_lab_", dir=dst_dir)
    try:
        with os.fdopen(fd, "wb") as out_fh, open(src_path, "rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
            out_fh.flush()
            os.fchmod(out_fh.fileno(), 0o700)
        os.replace(tmp_path, dst_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return dst_path


def ring_size_bytes(ring_dir: str) -> int:
    if not os.path.isdir(ring_dir):
        return 0
    total = 0
    for name in os.listdir(ring_dir):
        path = os.path.join(ring_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def _paths_size_bytes(paths: Iterable[str]) -> int:
    total = 0
    for path in paths:
        if not path or os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def trim_ring(
    ring_dir: str,
    cap_bytes: int,
    exclude_paths: Optional[Iterable[str]] = None,
) -> int:
    """Enforce ``cap_bytes`` on ``ring_dir`` by deleting oldest regular files first.

    Any paths listed in ``exclude_paths`` (normalized via ``os.path.realpath``) are
    skipped so active open capture files are never unlinked underneath a writer.
    Returns the number of files removed.
    """
    if not os.path.isdir(ring_dir) or cap_bytes < 0:
        return 0

    excluded: Set[str] = (
        {os.path.realpath(path) for path in exclude_paths if path}
        if exclude_paths is not None
        else set()
    )

    removed = 0
    while ring_size_bytes(ring_dir) > cap_bytes:
        candidates: List[Tuple[float, str, str]] = []
        for name in os.listdir(ring_dir):
            path = os.path.join(ring_dir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if excluded and os.path.realpath(path) in excluded:
                continue
            try:
                st = os.stat(path)
                candidates.append((st.st_mtime, name, path))
            except OSError:
                continue
        if not candidates:
            break
        candidates.sort()
        _, _, oldest_path = candidates[0]
        try:
            os.unlink(oldest_path)
            removed += 1
        except OSError:
            break
    return removed


def verify_dms_info_output(output: str) -> Dict[str, object]:
    """Validate QCSuper ``--info`` output for TB-X704V MSM8953 + MPSS firmware strings."""
    text = output or ""
    has_msm = "MSM8953" in text
    has_mpss = "MPSS" in text
    return {
        "verified": bool(has_msm and has_mpss),
        "msm8953_present": has_msm,
        "mpss_present": has_mpss,
        "raw_excerpt": text.strip()[:512],
    }


def inspect_dlf_file(dlf_path: str) -> Dict[str, object]:
    """Scan a QCSuper DLF file (12-byte log headers) for real LTE RRC MIB and PHY RSSI logs.

    Header layout (little-endian, 12 bytes):
    - ``uint16 length`` (total record length including 12-byte header)
    - ``uint16 log_code`` (e.g. ``0xB0C0`` LTE RRC OTA, ``0xB112`` PHY RSSI)
    - ``uint64 qc_timestamp``
    """
    rrc_count = 0
    phy_count = 0
    rssi_values: List[int] = []

    if not os.path.isfile(dlf_path):
        return {
            "rrc_mib_0xb0c0": 0,
            "phy_rssi_0xb112": 0,
            "phy_rssi_dbm_min": None,
            "phy_rssi_dbm_max": None,
        }

    with open(dlf_path, "rb") as fh:
        while True:
            hdr = fh.read(12)
            if len(hdr) < 12:
                break
            length, log_code = struct.unpack("<HH", hdr[:4])
            if length < 12:
                # Malformed length; avoid infinite loop and stop scanning corrupt tail.
                break
            body_len = length - 12
            body = fh.read(body_len)
            if len(body) < body_len:
                break

            if log_code == LOG_LTE_RRC_OTA and body_len > 0:
                rrc_count += 1
            elif log_code == LOG_PHY_SERVING_RSSI and body_len > PHY_RSSI_OFFSET:
                raw_rssi = body[PHY_RSSI_OFFSET]
                rssi_dbm = raw_rssi - 256 if raw_rssi >= 128 else raw_rssi
                if PHY_RSSI_MIN_DBM <= rssi_dbm <= PHY_RSSI_MAX_DBM:
                    phy_count += 1
                    rssi_values.append(rssi_dbm)

    return {
        "rrc_mib_0xb0c0": rrc_count,
        "phy_rssi_0xb112": phy_count,
        "phy_rssi_dbm_min": min(rssi_values) if rssi_values else None,
        "phy_rssi_dbm_max": max(rssi_values) if rssi_values else None,
    }


def inspect_ring_dlfs(ring_dir: str) -> Dict[str, object]:
    """Aggregate real-signal DLF counts across all ``.dlf`` files in ``ring_dir``."""
    total_rrc = 0
    total_phy = 0
    rssi_min: Optional[int] = None
    rssi_max: Optional[int] = None

    if os.path.isdir(ring_dir):
        for name in sorted(os.listdir(ring_dir)):
            if not name.endswith(".dlf"):
                continue
            path = os.path.join(ring_dir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            stats = inspect_dlf_file(path)
            total_rrc += int(stats["rrc_mib_0xb0c0"])
            total_phy += int(stats["phy_rssi_0xb112"])
            f_min = stats["phy_rssi_dbm_min"]
            f_max = stats["phy_rssi_dbm_max"]
            if f_min is not None:
                rssi_min = f_min if rssi_min is None else min(rssi_min, int(f_min))
            if f_max is not None:
                rssi_max = f_max if rssi_max is None else max(rssi_max, int(f_max))

    return {
        "rrc_mib_0xb0c0": total_rrc,
        "phy_rssi_0xb112": total_phy,
        "phy_rssi_dbm_min": rssi_min,
        "phy_rssi_dbm_max": rssi_max,
    }


def validate_readonly_efs_commands(commands: Sequence[str]) -> List[str]:
    """Ensure every EFS shell command is strictly a single printable read-only line.

    Raises ``ValueError`` if any line break, control character, write command,
    or unknown command is supplied.
    """
    validated: List[str] = []
    for raw_cmd in commands:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_cmd):
            raise ValueError(
                f"EFS command contains forbidden control characters: {raw_cmd!r}"
            )
        if raw_cmd and raw_cmd.splitlines() != [raw_cmd]:
            raise ValueError(
                f"EFS command must be a single line without line breaks: {raw_cmd!r}"
            )
        stripped = raw_cmd.strip()
        if not stripped:
            continue
        tokens = shlex.split(stripped)
        if not tokens:
            continue
        verb = tokens[0].lower()
        if verb in FORBIDDEN_EFS_COMMANDS:
            raise ValueError(f"Write EFS command forbidden in lab probe: {verb!r}")
        if verb not in READONLY_EFS_COMMANDS:
            raise ValueError(
                f"EFS command {verb!r} is not in read-only allowlist "
                f"{sorted(READONLY_EFS_COMMANDS)}"
            )
        validated.append(shlex.join(tokens))
    return validated


def _close_proc_streams(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def terminate_process_group(proc: Optional[subprocess.Popen], grace_seconds: float = 3.0) -> None:
    """Terminate a child process and its process group cleanly (SIGTERM then SIGKILL)."""
    if proc is None:
        return
    if proc.poll() is not None:
        _close_proc_streams(proc)
        return

    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _close_proc_streams(proc)
            return
        time.sleep(0.05)

    try:
        if pgid is not None and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass

    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    _close_proc_streams(proc)


class _IptablesLoopbackGuard:
    """Temporary iptables rule restricting port 43555 to loopback only.

    Because vendored ``adb_bridge.c:L763`` binds ``INADDR_ANY`` on port 43555,
    this guard drops non-loopback ingress to that port for the lifetime of the probe.
    """

    def __init__(self, port: int, enabled: bool = True) -> None:
        self.port = port
        self.enabled = enabled
        self.active = False
        self.last_error: Optional[str] = None

    def _rule_args(self, action: str) -> List[str]:
        return [
            "iptables",
            action,
            "INPUT",
            "!",
            "-i",
            "lo",
            "-p",
            "tcp",
            "--dport",
            str(self.port),
            "-j",
            "DROP",
        ]

    def install(self) -> bool:
        self.active = False
        self.last_error = None
        if not self.enabled:
            return False
        if shutil.which("iptables") is None:
            self.last_error = "iptables binary not found in PATH"
            return False
        try:
            res = subprocess.run(
                self._rule_args("-I"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                self.active = True
            else:
                stderr_text = (res.stderr or b"").decode("utf-8", "replace").strip()
                if stderr_text:
                    self.last_error = (
                        f"iptables exited with code {res.returncode}: {stderr_text[:256]}"
                    )
                else:
                    self.last_error = f"iptables exited with code {res.returncode}"
                self.active = False
        except subprocess.TimeoutExpired as exc:
            self.active = False
            self.last_error = f"iptables timed out after {exc.timeout}s"
        except OSError as exc:
            self.active = False
            self.last_error = f"iptables execution failed: {exc}"
        return self.active

    def remove(self) -> None:
        if not self.active:
            return
        try:
            subprocess.run(
                self._rule_args("-D"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self.active = False


class StandaloneDiagProbe:
    """Orchestrates the isolated ``adb_bridge`` + QCSuper untethered DIAG probe."""

    def __init__(
        self,
        config: ProbeConfig,
        env: Optional[Dict[str, str]] = None,
        *,
        rss_sampler: Optional[Callable[[], Tuple[float, Dict[str, float]]]] = None,
        oom_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.config = config
        self.env = os.environ if env is None else env
        self._lock_fd: Optional[int] = None
        self._stop_event = threading.Event()
        self._children: List[subprocess.Popen] = []
        self._children_lock = threading.Lock()
        self._bridge_errors_lock = threading.Lock()
        self._bridge_eio_einval_count = 0
        self._bridge_eio_einval_lines: List[str] = []
        self._capture_log_paths: List[str] = []
        self._rss_samples: List[Dict[str, Any]] = []
        self._peak_total_rss_mb: float = 0.0
        self._peak_lab_rss_mb: float = 0.0
        self._rss_sampler = rss_sampler
        self._oom_fn = oom_fn
        self._iptables_guard = _IptablesLoopbackGuard(
            port=config.tcp_port,
            enabled=config.enable_iptables_guard,
        )

    def _register_child(self, proc: subprocess.Popen) -> None:
        with self._children_lock:
            self._children.append(proc)

    def _cleanup_children(self) -> None:
        with self._children_lock:
            children = list(self._children)
            self._children.clear()
        for proc in reversed(children):
            terminate_process_group(proc)

    def request_stop(self, signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()
        self._cleanup_children()

    def _wait_for_bridge_ready(self, proc: subprocess.Popen) -> bool:
        """Wait for adb_bridge readiness banner or loopback TCP listen, retaining EIO/EINVAL lines."""
        ready_event = threading.Event()

        def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    line = raw_line.decode("utf-8", "replace").strip()
                    if DEFAULT_BRIDGE_READY_BANNER in line:
                        ready_event.set()
                    if line and is_eio_einval_line(line):
                        with self._bridge_errors_lock:
                            self._bridge_eio_einval_count += 1
                            if len(self._bridge_eio_einval_lines) < 50:
                                self._bridge_eio_einval_lines.append(line[:256])
            except OSError:
                pass

        reader = threading.Thread(target=_drain_stdout, daemon=True)
        reader.start()

        deadline = time.monotonic() + self.config.bridge_ready_timeout
        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return False
            if proc.poll() is not None:
                return False
            if ready_event.is_set():
                return True
            if self._tcp_port_open(self.config.tcp_host, self.config.tcp_port):
                return True
            time.sleep(0.1)
        return ready_event.is_set() or self._tcp_port_open(
            self.config.tcp_host, self.config.tcp_port
        )

    def _sample_rss_once(self) -> Dict[str, Any]:
        all_patterns = tuple(dict.fromkeys((*DEFAULT_PRODUCTION_PROC_PATTERNS, *LAB_PROC_PATTERNS)))
        if self._rss_sampler is not None:
            total_mb, procs = self._rss_sampler()
            lab_mb = total_mb
            prod_mb = 0.0
        else:
            total_mb, procs = measure_pipeline_rss_mb(
                proc_root=self.config.proc_root,
                patterns=all_patterns,
            )
            prod_mb, _ = measure_pipeline_rss_mb(
                proc_root=self.config.proc_root,
                patterns=DEFAULT_PRODUCTION_PROC_PATTERNS,
            )
            lab_mb, _ = measure_pipeline_rss_mb(
                proc_root=self.config.proc_root,
                patterns=LAB_PROC_PATTERNS,
            )
        sample = {
            "ts": _utc_iso(),
            "production_rss_mb": float(prod_mb),
            "lab_rss_mb": float(lab_mb),
            "total_rss_mb": float(total_mb),
            "mem_available_mb": read_mem_available_mb(proc_root=self.config.proc_root),
            "process_count": len(procs),
        }
        self._rss_samples.append(sample)
        self._peak_total_rss_mb = max(self._peak_total_rss_mb, float(total_mb))
        self._peak_lab_rss_mb = max(self._peak_lab_rss_mb, float(lab_mb))
        return sample

    @staticmethod
    def _tcp_port_open(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            return False

    def _qcsuper_base_cmd(self) -> List[str]:
        return [
            self.config.python_executable,
            self.config.qcsuper_script,
            "--tcp",
            f"{self.config.tcp_host}:{self.config.tcp_port}",
        ]

    def _run_dms_info(self) -> Dict[str, object]:
        cmd = self._qcsuper_base_cmd() + ["--info"]
        cwd = os.path.dirname(os.path.abspath(self.config.qcsuper_script))
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._register_child(proc)
        try:
            out_bytes, _ = proc.communicate(timeout=self.config.info_timeout)
        except subprocess.TimeoutExpired:
            terminate_process_group(proc)
            return verify_dms_info_output("")
        return verify_dms_info_output(out_bytes.decode("utf-8", "replace"))

    def _resolve_capture_log_dir(self) -> str:
        if self.config.log_dir:
            return os.path.abspath(self.config.log_dir)
        if self.config.report_path:
            return os.path.dirname(os.path.abspath(self.config.report_path))
        return os.path.dirname(os.path.abspath(self.config.ring_dir))

    def _run_capture_window(self) -> Tuple[str, str, int]:
        os.makedirs(self.config.ring_dir, exist_ok=True)
        log_dir = self._resolve_capture_log_dir()
        if not self.config.quiet:
            os.makedirs(log_dir, exist_ok=True)

        cwd = os.path.dirname(os.path.abspath(self.config.qcsuper_script))
        trimmed = 0
        deadline = time.monotonic() + self.config.capture_seconds
        window_idx = 0
        pcap_path = ""
        dlf_path = ""
        last_rss_ts = 0.0
        rss_interval = max(0.2, float(self.config.rss_sample_interval_s))

        while not self._stop_event.is_set():
            ts = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
            suffix = f"_{window_idx}" if window_idx > 0 else ""
            pcap_path = os.path.join(self.config.ring_dir, f"lab_cap_{ts}{suffix}.pcap")
            dlf_path = os.path.join(self.config.ring_dir, f"lab_cap_{ts}{suffix}.dlf")
            if os.path.exists(pcap_path) or os.path.exists(dlf_path):
                window_idx += 1
                pcap_path = os.path.join(
                    self.config.ring_dir, f"lab_cap_{ts}_{window_idx}.pcap"
                )
                dlf_path = os.path.join(
                    self.config.ring_dir, f"lab_cap_{ts}_{window_idx}.dlf"
                )

            cmd = self._qcsuper_base_cmd() + [
                "--pcap-dump",
                pcap_path,
                "--dlf-dump",
                dlf_path,
            ]

            log_fh = None
            if self.config.quiet:
                stdout_target: object = subprocess.DEVNULL
            else:
                log_path = os.path.join(log_dir, f"qcsuper_{ts}_{window_idx}.log")
                self._capture_log_paths.append(log_path)
                log_fh = open(log_path, "wb")
                stdout_target = log_fh

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=stdout_target,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            finally:
                if log_fh is not None:
                    log_fh.close()

            self._register_child(proc)
            # Take an immediate RSS sample as capture starts.
            self._sample_rss_once()
            last_rss_ts = time.monotonic()

            active_paths = {pcap_path, dlf_path}
            rotated_early = False
            while time.monotonic() < deadline:
                if self._stop_event.is_set():
                    break
                if proc.poll() is not None:
                    break
                now_mono = time.monotonic()
                if now_mono - last_rss_ts >= rss_interval:
                    self._sample_rss_once()
                    last_rss_ts = now_mono
                trimmed += trim_ring(
                    self.config.ring_dir,
                    self.config.ring_cap_bytes,
                    exclude_paths=active_paths,
                )
                if (
                    self.config.ring_cap_bytes >= 0
                    and _paths_size_bytes(active_paths) > self.config.ring_cap_bytes
                ):
                    rotated_early = True
                    break
                time.sleep(0.2)

            terminate_process_group(proc)
            trimmed += trim_ring(self.config.ring_dir, self.config.ring_cap_bytes)

            if not rotated_early or time.monotonic() >= deadline:
                break
            window_idx += 1

        if not self._rss_samples:
            self._sample_rss_once()

        return pcap_path, dlf_path, trimmed

    def _run_readonly_efs_probe(self) -> Dict[str, object]:
        validated = validate_readonly_efs_commands(self.config.efs_commands)
        cmd = self._qcsuper_base_cmd() + ["--efs-shell"]
        cwd = os.path.dirname(os.path.abspath(self.config.qcsuper_script))
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._register_child(proc)
        script = "\n".join(validated + ["quit"]) + "\n"
        try:
            out_bytes, _ = proc.communicate(
                input=script.encode("utf-8"),
                timeout=self.config.efs_timeout,
            )
            text = out_bytes.decode("utf-8", "replace")
            ok = proc.returncode == 0 and bool(text.strip())
        except subprocess.TimeoutExpired:
            terminate_process_group(proc)
            text = ""
            ok = False
        return {
            "enabled": True,
            "verified": ok,
            "commands": validated,
            "output_excerpt": text.strip()[:512],
        }

    def run(self) -> Tuple[int, Dict[str, object]]:
        """Execute the gated standalone DIAG probe and return ``(exit_code, report)``."""
        # 1. Opt-in gate (zero side effects if unset).
        if not is_opt_in_enabled(self.env):
            report = _base_report("STANDBY", "OPT_IN_REQUIRED", self.config)
            write_report(report, self.config.report_path)
            return 0, report

        # Validate EFS commands up front before touching lockfiles or hardware.
        if self.config.efs_probe:
            validate_readonly_efs_commands(self.config.efs_commands)

        # 2. Non-blocking exclusive lockfile.
        self._lock_fd = acquire_exclusive_lock(self.config.lockfile)
        if self._lock_fd is None:
            report = _base_report("STANDBY", "LOCKFILE_CONTENDED", self.config)
            write_report(report, self.config.report_path)
            return 0, report

        prev_sigterm = None
        prev_sigint = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            prev_sigterm = signal.signal(signal.SIGTERM, self.request_stop)
            prev_sigint = signal.signal(signal.SIGINT, self.request_stop)
            installed_signals = True

        try:
            # 3. Check for /dev/diag availability and production lte_watch.py contention.
            lte_pids, diag_pids = find_diag_conflicts(
                diag_path=self.config.diag_path,
                proc_root=self.config.proc_root,
            )
            if lte_pids:
                report = _base_report("STANDBY", "LTE_WATCH_ACTIVE", self.config)
                report["conflict_pids"] = lte_pids
                write_report(report, self.config.report_path)
                return 0, report

            if diag_pids:
                report = _base_report("STANDBY", "DIAG_BUSY", self.config)
                report["conflict_pids"] = diag_pids
                write_report(report, self.config.report_path)
                return 0, report

            if not os.path.exists(self.config.diag_path):
                report = _base_report("STANDBY", "DIAG_MISSING", self.config)
                write_report(report, self.config.report_path)
                return 0, report

            # 4. Enforce loopback exposure restriction for port 43555 (INADDR_ANY caveat)
            # installed before staging so no subprocess runs between staging and launch.
            guard_active = self._iptables_guard.install()
            if self.config.enable_iptables_guard and not guard_active:
                report = _base_report("FAIL", "IPTABLES_GUARD_FAILED", self.config)
                report["exposure_guard"]["iptables_guard_active"] = False
                if self._iptables_guard.last_error:
                    report["exposure_guard"]["iptables_guard_error"] = (
                        self._iptables_guard.last_error
                    )
                write_report(report, self.config.report_path)
                return 1, report

            # 5. Stage vendored ARM64 adb_bridge binary in a verified 0700 directory.
            staged_bin = stage_adb_bridge(self.config.bridge_src, self.config.bridge_dst)

            # 6. Re-verify staged binary trust immediately before launching adb_bridge.
            _verify_staged_binary(staged_bin)
            bridge_cmd = list(self.config.bridge_cmd_prefix) + [staged_bin]
            bridge_proc = subprocess.Popen(
                bridge_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._register_child(bridge_proc)

            if not self._wait_for_bridge_ready(bridge_proc):
                status = "STOPPED" if self._stop_event.is_set() else "FAIL"
                reason = "TERMINATED" if self._stop_event.is_set() else "BRIDGE_NOT_READY"
                report = _base_report(status, reason, self.config)
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                write_report(report, self.config.report_path)
                return (0 if status == "STOPPED" else 1), report

            # 7. Verify DMS --info handshake (MSM8953 + MPSS).
            dms_info = self._run_dms_info()
            if self._stop_event.is_set():
                report = _base_report("STOPPED", "TERMINATED", self.config)
                report["dms_info"] = dms_info
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                write_report(report, self.config.report_path)
                return 0, report

            # 8. Capture DLF + PCAP into size-capped lab ring while sampling RSS & OOM.
            effective_oom_fn = self._oom_fn if self._oom_fn is not None else check_dmesg_oom
            oom_pre = effective_oom_fn()
            capture_ts_start = _utc_iso()
            capture_t0 = time.monotonic()
            _, _, trimmed = self._run_capture_window()
            capture_elapsed_sec = round(max(0.0, time.monotonic() - capture_t0), 2)
            oom_post = effective_oom_fn()
            pre_oom_events = list(oom_pre.get("oom_events") or [])
            post_oom_events = list(oom_post.get("oom_events") or [])
            new_oom_events = [e for e in post_oom_events if e not in pre_oom_events]
            frames = inspect_ring_dlfs(self.config.ring_dir)

            # 9. Optional read-only EFS2 probe.
            efs_result: Dict[str, object] = {
                "enabled": self.config.efs_probe,
                "verified": False,
                "commands": [],
                "output_excerpt": "",
            }
            if self.config.efs_probe and not self._stop_event.is_set():
                efs_result = self._run_readonly_efs_probe()

            # Aggregate EIO/EINVAL errors from adb_bridge stdout/stderr and QCSuper logs.
            with self._bridge_errors_lock:
                bridge_err_count = self._bridge_eio_einval_count
                bridge_err_lines = list(self._bridge_eio_einval_lines)
            qcsuper_err_count = 0
            qcsuper_err_lines: List[str] = []
            for log_path in self._capture_log_paths:
                cnt, excerpts = scan_log_file_eio_einval(log_path)
                qcsuper_err_count += cnt
                for ex in excerpts:
                    if len(qcsuper_err_lines) < 50:
                        qcsuper_err_lines.append(ex)
            total_eio_einval = bridge_err_count + qcsuper_err_count
            max_eio_einval = int(GRADUATION_CRITERIA["max_eio_einval_errors"])  # type: ignore[arg-type]
            rss_budget_mb = float(GRADUATION_CRITERIA["max_rss_mb"])  # type: ignore[arg-type]
            peak_total_rss_mb = round(self._peak_total_rss_mb, 2)
            peak_lab_rss_mb = round(self._peak_lab_rss_mb, 2)
            rss_within_budget = peak_total_rss_mb < rss_budget_mb

            if self._stop_event.is_set():
                status = "STOPPED"
                reason = "TERMINATED"
                exit_code = 0
            else:
                real_signal_ok = (
                    bool(dms_info["verified"])
                    and int(frames["rrc_mib_0xb0c0"]) > 0
                    and int(frames["phy_rssi_0xb112"]) > 0
                )
                if not real_signal_ok:
                    status = "FAIL"
                    reason = "MISSING_REAL_SIGNAL"
                    exit_code = 1
                elif total_eio_einval > max_eio_einval:
                    status = "FAIL"
                    reason = "EIO_EINVAL_ERRORS_DETECTED"
                    exit_code = 1
                elif not rss_within_budget:
                    status = "FAIL"
                    reason = "RSS_BUDGET_EXCEEDED"
                    exit_code = 1
                elif new_oom_events:
                    status = "FAIL"
                    reason = "OOM_EVENTS_DETECTED"
                    exit_code = 1
                else:
                    status = "PASS"
                    reason = "REAL_SIGNAL_VERIFIED"
                    exit_code = 0

            report = _base_report(status, reason, self.config)
            report["dms_info"] = dms_info
            report["frames"] = frames
            report["efs_probe"] = efs_result
            report["exposure_guard"]["iptables_guard_active"] = guard_active
            report["eio_einval"] = {
                "count": total_eio_einval,
                "bridge_count": bridge_err_count,
                "qcsuper_count": qcsuper_err_count,
                "max_allowed": max_eio_einval,
                "sample_lines": (bridge_err_lines + qcsuper_err_lines)[:50],
            }
            report["rss"] = {
                "peak_total_rss_mb": peak_total_rss_mb,
                "peak_lab_rss_mb": peak_lab_rss_mb,
                "budget_mb": rss_budget_mb,
                "within_budget": rss_within_budget,
                "samples_count": len(self._rss_samples),
            }
            ring_files = (
                [
                    name
                    for name in os.listdir(self.config.ring_dir)
                    if os.path.isfile(os.path.join(self.config.ring_dir, name))
                ]
                if os.path.isdir(self.config.ring_dir)
                else []
            )
            report["ring"] = {
                "dir": self.config.ring_dir,
                "cap_bytes": self.config.ring_cap_bytes,
                "bytes": ring_size_bytes(self.config.ring_dir),
                "files": len(ring_files),
                "trimmed": trimmed,
            }

            soak_out_dir = self._resolve_capture_log_dir()
            soak_failures: List[str] = []
            if status != "PASS":
                soak_failures.append(f"probe_status={status}:{reason}")
            if total_eio_einval > max_eio_einval:
                soak_failures.append(f"eio_einval_errors={total_eio_einval} > {max_eio_einval}")
            if not rss_within_budget:
                soak_failures.append(f"peak_total_rss_mb={peak_total_rss_mb} >= {rss_budget_mb}")
            if new_oom_events:
                soak_failures.append(f"{len(new_oom_events)} new OOM event(s) detected")

            avail_vals = [
                float(s["mem_available_mb"])
                for s in self._rss_samples
                if s.get("mem_available_mb") is not None
            ]
            soak_report: Dict[str, Any] = {
                "schema_version": 1,
                "module": "standalone_diag_probe",
                "ts_start": capture_ts_start,
                "ts_end": _utc_iso(),
                "status": "PASS" if not soak_failures else "FAIL",
                "failure_reasons": soak_failures,
                "rss_budget_mb": rss_budget_mb,
                "peak_total_rss_mb": peak_total_rss_mb,
                "peak_lab_rss_mb": peak_lab_rss_mb,
                "min_mem_available_mb": round(min(avail_vals), 2) if avail_vals else None,
                "samples_count": len(self._rss_samples),
                "duration_nominal_sec": round(float(self.config.capture_seconds), 2),
                "elapsed_sec": capture_elapsed_sec,
                "dmesg_accessible": bool(oom_post.get("accessible", False)),
                "new_oom_events": new_oom_events,
                "eio_einval_errors": total_eio_einval,
                "counters": {
                    "eio_einval_errors": total_eio_einval,
                    "bridge_eio_einval_errors": bridge_err_count,
                    "qcsuper_eio_einval_errors": qcsuper_err_count,
                },
                "dms_verified": bool(dms_info["verified"]),
                "frames": frames,
                "loopback_bind_verified": bool(self.config.loopback_bind_verified),
                "cold_reboot_verified": bool(self.config.cold_reboot_verified),
                "samples": self._rss_samples,
            }
            ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            soak_file = os.path.join(soak_out_dir, f"soak_{ts_slug}.json")
            latest_soak_file = os.path.join(soak_out_dir, "latest_soak.json")
            write_report(soak_report, soak_file)
            write_report(soak_report, latest_soak_file)
            soak_report["soak_file"] = soak_file
            soak_report["latest_file"] = latest_soak_file
            report["soak"] = soak_report

            write_report(report, self.config.report_path)
            return exit_code, report
        finally:
            self._cleanup_children()
            self._iptables_guard.remove()
            release_exclusive_lock(self._lock_fd)
            self._lock_fd = None
            if installed_signals:
                signal.signal(signal.SIGTERM, prev_sigterm)
                signal.signal(signal.SIGINT, prev_sigint)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Opt-in isolated lab probe for untethered Qualcomm DIAG capture via "
            "vendored ARM64 adb_bridge + QCSuper."
        )
    )
    parser.add_argument("--diag-path", default=DEFAULT_DIAG_PATH)
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE)
    parser.add_argument("--report-path", default=DEFAULT_REPORT_PATH)
    parser.add_argument("--bridge-src", default=DEFAULT_BRIDGE_SRC)
    parser.add_argument("--bridge-dst", default=DEFAULT_BRIDGE_DST)
    parser.add_argument("--qcsuper-script", default=DEFAULT_QCSUPER_SCRIPT)
    parser.add_argument("--ring-dir", default=DEFAULT_RING_DIR)
    parser.add_argument(
        "--ring-cap-bytes", type=int, default=DEFAULT_RING_CAP_BYTES
    )
    parser.add_argument("--tcp-host", default=DEFAULT_TCP_HOST)
    parser.add_argument("--tcp-port", type=int, default=DEFAULT_TCP_PORT)
    parser.add_argument(
        "--capture-seconds", type=float, default=DEFAULT_CAPTURE_SECONDS
    )
    parser.add_argument(
        "--bridge-ready-timeout", type=float, default=DEFAULT_BRIDGE_READY_TIMEOUT
    )
    parser.add_argument("--info-timeout", type=float, default=DEFAULT_INFO_TIMEOUT)
    parser.add_argument("--efs-timeout", type=float, default=DEFAULT_EFS_TIMEOUT)
    parser.add_argument(
        "--efs-probe",
        action="store_true",
        help="Optionally run read-only EFS2 commands (device_info, ls /).",
    )
    parser.add_argument(
        "--efs-cmd",
        action="append",
        dest="efs_commands",
        default=None,
        help="Read-only EFS command to run when --efs-probe is enabled (repeatable).",
    )
    parser.add_argument(
        "--bridge-cmd-prefix",
        default="",
        help="Optional command prefix for launching adb_bridge outside the chroot.",
    )
    parser.add_argument(
        "--no-iptables-guard",
        action="store_true",
        help="Skip best-effort iptables loopback guard on port 43555.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Redirect QCSuper capture logs to DEVNULL instead of per-window log files.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for per-window QCSuper capture logs (defaults to probe output dir).",
    )
    parser.add_argument(
        "--rss-sample-interval",
        type=float,
        default=5.0,
        help="Seconds between combined RSS samples during capture (default: 5.0).",
    )
    parser.add_argument(
        "--cold-reboot-verified",
        action="store_true",
        help="Operator attestation that cold-reboot soak test passed on TB-X704V.",
    )
    parser.add_argument(
        "--loopback-bind-verified",
        action="store_true",
        help="Operator attestation that rebuilt adb_bridge binds strictly to 127.0.0.1.",
    )
    parser.add_argument(
        "--gates",
        action="store_true",
        help="Evaluate graduation gates against recorded artifacts instead of running the probe.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory inspected when --gates is specified.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output when --gates is specified.",
    )
    return parser


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Untethered DMS handshake + real LTE RRC/PHY frames verified."""
    report_path = out_dir / Path(DEFAULT_REPORT_PATH).name
    soak_path = out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name
    report = load_json_opt(report_path)
    soak = load_json_opt(soak_path)
    if not report and not soak:
        return {
            "gate": 1,
            "name": "untethered_real_signal",
            "status": "PENDING",
            "reason": f"no probe or soak report found in {out_dir}",
        }

    dms_ok = bool(
        (report and isinstance(report.get("dms_info"), dict) and report["dms_info"].get("verified"))
        or (soak and soak.get("dms_verified") is True)
    )
    frames = (
        report.get("frames")
        if (report and isinstance(report.get("frames"), dict))
        else (soak.get("frames") if (soak and isinstance(soak.get("frames"), dict)) else {})
    )
    rrc_count = int(frames.get("rrc_mib_0xb0c0") or 0)
    phy_count = int(frames.get("phy_rssi_0xb112") or 0)

    failures: List[str] = []
    if not dms_ok:
        failures.append("DMS --info not verified")
    if rrc_count <= 0:
        failures.append("0 RRC 0xB0C0 frames captured")
    if phy_count <= 0:
        failures.append("0 PHY RSSI 0xB112 frames captured")

    if failures:
        return {
            "gate": 1,
            "name": "untethered_real_signal",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "rrc_mib_0xb0c0": rrc_count,
            "phy_rssi_0xb112": phy_count,
        }

    return {
        "gate": 1,
        "name": "untethered_real_signal",
        "status": "PASS",
        "reason": f"DMS verified with {rrc_count} RRC and {phy_count} PHY frames",
        "rrc_mib_0xb0c0": rrc_count,
        "phy_rssi_0xb112": phy_count,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute untethered soak with 0 EIO/EINVAL errors, RSS < 350 MB, 0 OOM."""
    min_duration_sec = float(GRADUATION_CRITERIA["min_untethered_capture_minutes"]) * 60.0  # type: ignore[arg-type]
    rss_budget_mb = float(GRADUATION_CRITERIA["max_rss_mb"])  # type: ignore[arg-type]
    max_eio = int(GRADUATION_CRITERIA["max_eio_einval_errors"])  # type: ignore[arg-type]
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_diag_stability",
        soak_filename=Path(DEFAULT_SOAK_REPORT_PATH).name,
        min_duration_sec=min_duration_sec,
        rss_budget_mb=rss_budget_mb,
        use_nominal_duration=True,
        max_counters={"eio_einval_errors": max_eio},
    )


def evaluate_gate_3(
    out_dir: Path,
    *,
    cold_reboot_verified: bool = False,
    loopback_bind_verified: bool = False,
) -> Dict[str, Any]:
    """Gate 3: Loopback-only adb_bridge rebuild + operator cold-reboot soak verification."""
    req_loopback = bool(GRADUATION_CRITERIA["require_loopback_bind_patch"])
    req_reboot = bool(GRADUATION_CRITERIA["require_cold_reboot_soak_test"])

    soak = load_json_opt(out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name)
    reboot_art = load_json_opt(out_dir / "cold_reboot_verified.json")
    loopback_art = load_json_opt(out_dir / "loopback_bind_verified.json")

    loopback_ok = (
        (not req_loopback)
        or loopback_bind_verified
        or bool(loopback_art and loopback_art.get("verified") is True)
        or bool(soak and soak.get("loopback_bind_verified") is True)
    )
    reboot_ok = (
        (not req_reboot)
        or cold_reboot_verified
        or bool(reboot_art and reboot_art.get("verified") is True)
        or bool(soak and soak.get("cold_reboot_verified") is True)
    )

    if loopback_ok and reboot_ok:
        return {
            "gate": 3,
            "name": "hardening_and_cold_reboot_soak",
            "status": "PASS",
            "reason": "loopback-only adb_bridge and cold-reboot soak verified",
        }

    if (reboot_art and reboot_art.get("verified") is False) or (
        loopback_art and loopback_art.get("verified") is False
    ):
        return {
            "gate": 3,
            "name": "hardening_and_cold_reboot_soak",
            "status": "FAIL",
            "reason": "hardening or cold-reboot verification artifact recorded verified=false",
        }

    missing: List[str] = []
    if not loopback_ok:
        missing.append("loopback_bind_verified")
    if not reboot_ok:
        missing.append("cold_reboot_verified")
    return {
        "gate": 3,
        "name": "hardening_and_cold_reboot_soak",
        "status": "PENDING",
        "reason": f"operator attestation required for: {', '.join(missing)}",
    }


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    cold_reboot_verified: bool = False,
    loopback_bind_verified: bool = False,
) -> Dict[str, Any]:
    targets = tuple(GRADUATION_CRITERIA["target_production_files"])  # type: ignore[arg-type]
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(
        out_dir,
        cold_reboot_verified=cold_reboot_verified,
        loopback_bind_verified=loopback_bind_verified,
    )
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            + ", ".join(targets)
        ),
        targets=targets,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.gates:
        gate_argv: List[str] = ["--out-dir", str(args.out_dir)]
        if args.json:
            gate_argv.append("--json")
        if args.cold_reboot_verified:
            gate_argv.append("--cold-reboot-verified")
        if args.loopback_bind_verified:
            gate_argv.append("--loopback-bind-verified")

        def _extra(p: argparse.ArgumentParser) -> None:
            p.add_argument("--cold-reboot-verified", action="store_true")
            p.add_argument("--loopback-bind-verified", action="store_true")

        return run_gates_cli(
            description="Evaluate standalone_diag_probe graduation gates (Gates 1-4).",
            banner="STANDALONE-DIAG-LAB GATES",
            default_out_dir=DEFAULT_OUT_DIR,
            evaluate_fn=lambda gargs: evaluate_all_gates(
                gargs.out_dir,
                cold_reboot_verified=bool(gargs.cold_reboot_verified),
                loopback_bind_verified=bool(gargs.loopback_bind_verified),
            ),
            extra_args_fn=_extra,
            argv=gate_argv,
        )

    efs_commands = (
        tuple(args.efs_commands)
        if args.efs_commands
        else ("device_info", "ls /")
    )
    prefix = tuple(shlex.split(args.bridge_cmd_prefix)) if args.bridge_cmd_prefix else ()
    config = ProbeConfig(
        diag_path=args.diag_path,
        lockfile=args.lockfile,
        report_path=args.report_path,
        bridge_src=args.bridge_src,
        bridge_dst=args.bridge_dst,
        qcsuper_script=args.qcsuper_script,
        ring_dir=args.ring_dir,
        ring_cap_bytes=args.ring_cap_bytes,
        tcp_host=args.tcp_host,
        tcp_port=args.tcp_port,
        capture_seconds=args.capture_seconds,
        bridge_ready_timeout=args.bridge_ready_timeout,
        info_timeout=args.info_timeout,
        efs_timeout=args.efs_timeout,
        efs_probe=args.efs_probe,
        efs_commands=efs_commands,
        bridge_cmd_prefix=prefix,
        enable_iptables_guard=not args.no_iptables_guard,
        quiet=args.quiet,
        log_dir=args.log_dir,
        rss_sample_interval_s=args.rss_sample_interval,
        cold_reboot_verified=args.cold_reboot_verified,
        loopback_bind_verified=args.loopback_bind_verified,
    )
    probe = StandaloneDiagProbe(config)
    code, report = probe.run()
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
