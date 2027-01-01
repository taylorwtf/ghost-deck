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
import hashlib
import ipaddress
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
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    from deck.lab.runtime import (
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lab_runtime_path,
        release_exclusive_lock,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from runtime import (  # type: ignore
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        lab_runtime_path,
        release_exclusive_lock,
        write_json_atomic as _runtime_write_json_atomic,
    )

# Default paths and constants matching the TB-X704V Ghost Deck layout.
ENV_OPT_IN = "DECK_LAB_STANDALONE_DIAG"
DEFAULT_DIAG_PATH = "/dev/diag"
DEFAULT_LOCKFILE = str(lab_runtime_path("standalone_diag_probe", "diag_lab.lock"))
DEFAULT_REPORT_PATH = str(lab_runtime_path("standalone_diag_probe", "diag_lab_report.json"))
DEFAULT_BRIDGE_DST = "/data/adb/edge-core/run/adb_bridge_lab"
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
    "ANDROID_NDK_HOME=<android-ndk> make -C "
    "deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge "
    "(or make -C deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge "
    "CC=<android-ndk>/toolchains/llvm/prebuilt/linux-x86_64/bin/"
    "aarch64-linux-android21-clang)"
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
DEFAULT_BRIDGE_DIR = os.path.dirname(DEFAULT_BRIDGE_SRC)
DEFAULT_BRIDGE_SOURCE_C = os.path.join(DEFAULT_BRIDGE_DIR, "adb_bridge.c")
DEFAULT_BRIDGE_MANIFEST = os.path.join(DEFAULT_BRIDGE_DIR, "adb_bridge.manifest.json")
ADB_BRIDGE_SOURCE_SHA256_PREFIX = b"ADB_BRIDGE_SOURCE_SHA256="
_EMBEDDED_SOURCE_SHA256_RE = re.compile(rb"ADB_BRIDGE_SOURCE_SHA256=([0-9a-f]{64})\x00")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_QCSUPER_SCRIPT = os.path.join(_DECK_DIR, "lte", "qcsuper", "qcsuper.py")


class BridgeFreshnessError(RuntimeError):
    """Raised when vendored/staged adb_bridge fails source or manifest parity checks."""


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
    verify_bridge_freshness: bool = True
    proc_root: str = "/proc"
    python_executable: str = sys.executable
    quiet: bool = False
    log_dir: Optional[str] = None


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
                "vendored ARM64 binary freshness is verified against "
                "adb_bridge.manifest.json before launch."
            ),
            "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
            "iptables_guard_active": False,
            "loopback_bind_verified": False,
        },
        "bridge_freshness": {
            "verified": False,
            "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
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


_TCP_LISTEN_STATE = "0A"


def _parse_proc_net_tcp_address(
    hex_addr: str,
    ipv6: bool = False,
) -> Optional[Tuple[str, bool]]:
    """Decode a Linux procfs ``net/tcp`` or ``net/tcp6`` local IP address.

    Returns ``(formatted_ip, is_loopback)`` or ``None`` if malformed.
    """
    try:
        if not ipv6:
            if len(hex_addr) != 8:
                return None
            raw = struct.pack("=I", int(hex_addr, 16))
            addr = ipaddress.IPv4Address(raw)
            return str(addr), addr.is_loopback
        if len(hex_addr) != 32:
            return None
        words = [int(hex_addr[i : i + 8], 16) for i in range(0, 32, 8)]
        raw = struct.pack("=4I", *words)
        addr6 = ipaddress.IPv6Address(raw)
        is_loopback = addr6.is_loopback or (
            addr6.ipv4_mapped is not None and addr6.ipv4_mapped.is_loopback
        )
        return f"[{addr6}]", is_loopback
    except ValueError:
        return None


def inspect_tcp_listeners(
    port: int,
    proc_root: str = "/proc",
) -> Dict[str, object]:
    """Inspect ``proc_root/net/tcp`` and ``proc_root/net/tcp6`` for listeners on ``port``.

    Only ``TCP_LISTEN`` (state ``0A``) entries matching ``port`` are inspected.
    """
    listening_addresses: List[str] = []
    non_loopback_listeners: List[str] = []
    seen_all: Set[str] = set()
    seen_non_loopback: Set[str] = set()
    proc_net_available = False

    for rel_path, is_ipv6 in (("net/tcp", False), ("net/tcp6", True)):
        table_path = os.path.join(proc_root, rel_path)
        try:
            with open(table_path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            proc_net_available = True
        except OSError:
            continue

        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            if parts[3].upper() != _TCP_LISTEN_STATE:
                continue
            local_field = parts[1]
            if ":" not in local_field:
                continue
            hex_ip, hex_port = local_field.rsplit(":", 1)
            try:
                listen_port = int(hex_port, 16)
            except ValueError:
                continue
            if listen_port != port:
                continue
            parsed = _parse_proc_net_tcp_address(hex_ip, ipv6=is_ipv6)
            if parsed is None:
                continue
            addr_str, is_loopback = parsed
            endpoint = f"{addr_str}:{port}"
            if endpoint not in seen_all:
                seen_all.add(endpoint)
                listening_addresses.append(endpoint)
            if not is_loopback and endpoint not in seen_non_loopback:
                seen_non_loopback.add(endpoint)
                non_loopback_listeners.append(endpoint)

    return {
        "proc_net_available": proc_net_available,
        "listening_addresses": listening_addresses,
        "non_loopback_listeners": non_loopback_listeners,
        "loopback_bind_verified": (
            proc_net_available
            and bool(listening_addresses)
            and not non_loopback_listeners
        ),
    }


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


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def extract_embedded_source_sha256(binary_path: str) -> Optional[str]:
    """Extract the embedded ``ADB_BRIDGE_SOURCE_SHA256=<hex>`` digest from *binary_path*."""
    with open(binary_path, "rb") as fh:
        data = fh.read()
    match = _EMBEDDED_SOURCE_SHA256_RE.search(data)
    if match is None:
        return None
    return match.group(1).decode("ascii")


def _resolve_bridge_sidecar_paths(bridge_src: str) -> Tuple[str, str]:
    bridge_dir = os.path.dirname(os.path.abspath(bridge_src))
    return (
        os.path.join(bridge_dir, "adb_bridge.manifest.json"),
        os.path.join(bridge_dir, "adb_bridge.c"),
    )


def verify_adb_bridge_freshness(
    binary_path: str,
    manifest_path: Optional[str] = None,
    source_path: Optional[str] = None,
) -> Dict[str, object]:
    """Verify *binary_path* matches its sidecar manifest, embedded digest, and ``adb_bridge.c``.

    Fails closed with :class:`BridgeFreshnessError` containing ``ADB_BRIDGE_NDK_REBUILD_CMD``
    on any missing file, malformed manifest, or SHA-256 mismatch.
    """
    default_manifest, default_source = _resolve_bridge_sidecar_paths(binary_path)
    manifest_file = manifest_path or default_manifest
    source_file = source_path or default_source

    if not os.path.isfile(manifest_file):
        raise BridgeFreshnessError(
            f"adb_bridge manifest missing at {manifest_file}. "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )
    try:
        with open(manifest_file, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeFreshnessError(
            f"adb_bridge manifest unreadable or invalid JSON ({manifest_file}: {exc}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        ) from exc

    if not isinstance(manifest, dict):
        raise BridgeFreshnessError(
            f"adb_bridge manifest must be a JSON object ({manifest_file}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )

    expected_source_sha = manifest.get("source_sha256")
    expected_binary_sha = manifest.get("binary_sha256")
    if not isinstance(expected_source_sha, str) or not _SHA256_HEX_RE.match(expected_source_sha):
        raise BridgeFreshnessError(
            f"adb_bridge manifest missing valid source_sha256 ({manifest_file}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )
    if not isinstance(expected_binary_sha, str) or not _SHA256_HEX_RE.match(expected_binary_sha):
        raise BridgeFreshnessError(
            f"adb_bridge manifest missing valid binary_sha256 ({manifest_file}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )

    if not os.path.isfile(binary_path):
        raise BridgeFreshnessError(
            f"adb_bridge binary missing at {binary_path}. "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )
    actual_binary_sha = _sha256_file(binary_path)
    if actual_binary_sha != expected_binary_sha:
        raise BridgeFreshnessError(
            f"adb_bridge binary digest mismatch for {binary_path} "
            f"(actual={actual_binary_sha}, manifest={expected_binary_sha}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )

    embedded_source_sha = extract_embedded_source_sha256(binary_path)
    if embedded_source_sha is None:
        raise BridgeFreshnessError(
            f"adb_bridge binary missing embedded ADB_BRIDGE_SOURCE_SHA256 marker "
            f"({binary_path}). Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )
    if embedded_source_sha != expected_source_sha:
        raise BridgeFreshnessError(
            f"adb_bridge embedded source digest mismatch for {binary_path} "
            f"(embedded={embedded_source_sha}, manifest={expected_source_sha}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )

    if not os.path.isfile(source_file):
        raise BridgeFreshnessError(
            f"adb_bridge.c source missing at {source_file}. "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )
    actual_source_sha = _sha256_file(source_file)
    if actual_source_sha != expected_source_sha:
        raise BridgeFreshnessError(
            f"adb_bridge binary is stale: {source_file} digest "
            f"(actual={actual_source_sha}) does not match manifest/binary "
            f"(expected={expected_source_sha}). "
            f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
        )

    helper_sources = manifest.get("helper_sources")
    if isinstance(helper_sources, dict):
        source_dir = os.path.dirname(os.path.abspath(source_file))
        for rel_name, expected_helper_sha in sorted(helper_sources.items()):
            if not isinstance(expected_helper_sha, str) or not _SHA256_HEX_RE.match(expected_helper_sha):
                raise BridgeFreshnessError(
                    f"adb_bridge manifest has invalid digest for helper {rel_name} ({manifest_file}). "
                    f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
                )
            helper_path = os.path.join(source_dir, rel_name)
            if os.path.isfile(helper_path):
                actual_helper_sha = _sha256_file(helper_path)
                if actual_helper_sha != expected_helper_sha:
                    raise BridgeFreshnessError(
                        f"adb_bridge binary is stale: {helper_path} digest "
                        f"(actual={actual_helper_sha}) does not match manifest "
                        f"(expected={expected_helper_sha}). "
                        f"Rebuild with: {ADB_BRIDGE_NDK_REBUILD_CMD}"
                    )

    return {
        "verified": True,
        "source_sha256": actual_source_sha,
        "binary_sha256": actual_binary_sha,
        "manifest_path": manifest_file,
        "source_path": source_file,
        "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
    }


def _verify_staged_binary(
    staged_path: str,
    *,
    verify_freshness: bool = True,
    manifest_path: Optional[str] = None,
    source_path: Optional[str] = None,
) -> Optional[Dict[str, object]]:
    """Verify via ``os.lstat`` that ``staged_path`` is an owner-only ``0700`` regular file.

    When ``verify_freshness`` is ``True`` (the default), also verifies that the staged
    binary matches the sidecar manifest, embedded source digest, and ``adb_bridge.c``.
    """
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
    if verify_freshness:
        return verify_adb_bridge_freshness(
            staged_path,
            manifest_path=manifest_path or DEFAULT_BRIDGE_MANIFEST,
            source_path=source_path or DEFAULT_BRIDGE_SOURCE_C,
        )
    return None


def stage_adb_bridge(
    src_path: str,
    dst_path: str,
    *,
    verify_freshness: bool = True,
    manifest_path: Optional[str] = None,
    source_path: Optional[str] = None,
) -> str:
    """Copy the vendored ARM64 ``adb_bridge`` binary to ``dst_path`` with mode ``0700``.

    Verifies directory trust across every parent component, refuses symlink destinations,
    verifies source/manifest freshness (unless explicitly disabled for test stubs), sets
    ``0700`` on the open temp file descriptor via ``os.fchmod``, and atomically replaces
    ``dst_path``.
    """
    if not os.path.isfile(src_path) or os.path.getsize(src_path) == 0:
        raise FileNotFoundError(f"Vendored adb_bridge binary missing or empty: {src_path}")
    if os.path.islink(dst_path):
        raise PermissionError(f"Refusing to overwrite symlink destination: {dst_path}")

    dst_dir = os.path.dirname(os.path.abspath(dst_path))
    _ensure_trusted_staging_dir(dst_dir)

    if verify_freshness:
        default_manifest, default_source = _resolve_bridge_sidecar_paths(src_path)
        verify_adb_bridge_freshness(
            src_path,
            manifest_path=manifest_path or default_manifest,
            source_path=source_path or default_source,
        )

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


def _is_qcsuper_log_name(name: str) -> bool:
    return name.startswith("qcsuper_") and name.endswith(".log")


def _qcsuper_logs_size_bytes(log_dir: str) -> int:
    if not os.path.isdir(log_dir):
        return 0
    total = 0
    for name in os.listdir(log_dir):
        if not _is_qcsuper_log_name(name):
            continue
        path = os.path.join(log_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def trim_capture_logs(
    log_dir: str,
    cap_bytes: int,
    exclude_paths: Optional[Iterable[str]] = None,
) -> int:
    """Enforce ``cap_bytes`` on regular ``qcsuper_*.log`` files in ``log_dir``.

    Skips symlinks, unrelated files, and any paths listed in ``exclude_paths``
    (normalized via ``os.path.realpath``). Returns the number of log files removed.
    """
    if not os.path.isdir(log_dir) or cap_bytes < 0:
        return 0

    excluded: Set[str] = (
        {os.path.realpath(path) for path in exclude_paths if path}
        if exclude_paths is not None
        else set()
    )

    removed = 0
    while _qcsuper_logs_size_bytes(log_dir) > cap_bytes:
        candidates: List[Tuple[float, str, str]] = []
        for name in os.listdir(log_dir):
            if not _is_qcsuper_log_name(name):
                continue
            path = os.path.join(log_dir, name)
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


def trim_ring(
    ring_dir: str,
    cap_bytes: int,
    exclude_paths: Optional[Iterable[str]] = None,
) -> int:
    """Enforce ``cap_bytes`` on ``ring_dir`` by deleting oldest regular files first.

    On tied modification timestamps, non-``.dlf`` files (such as ``.pcap`` and ``.log``)
    are unlinked before ``.dlf`` files. Any paths listed in ``exclude_paths``
    (normalized via ``os.path.realpath``) are skipped so active open capture files
    are never unlinked underneath a writer. Returns the number of files removed.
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
        candidates: List[Tuple[float, int, str, str]] = []
        for name in os.listdir(ring_dir):
            path = os.path.join(ring_dir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if excluded and os.path.realpath(path) in excluded:
                continue
            try:
                st = os.stat(path)
                candidates.append(
                    (st.st_mtime, 1 if name.endswith(".dlf") else 0, name, path)
                )
            except OSError:
                continue
        if not candidates:
            break
        candidates.sort()
        _, _, _, oldest_path = candidates[0]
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


def _empty_frame_stats() -> Dict[str, object]:
    return {
        "rrc_mib_0xb0c0": 0,
        "phy_rssi_0xb112": 0,
        "phy_rssi_dbm_min": None,
        "phy_rssi_dbm_max": None,
    }


def merge_frame_stats(
    base: Dict[str, object], addition: Dict[str, object]
) -> Dict[str, object]:
    """Merge two DLF frame-count dicts, summing counts and updating RSSI min/max."""
    total_rrc = int(base["rrc_mib_0xb0c0"]) + int(addition["rrc_mib_0xb0c0"])
    total_phy = int(base["phy_rssi_0xb112"]) + int(addition["phy_rssi_0xb112"])

    rssi_min = base["phy_rssi_dbm_min"]
    add_min = addition["phy_rssi_dbm_min"]
    if add_min is not None:
        rssi_min = int(add_min) if rssi_min is None else min(int(rssi_min), int(add_min))

    rssi_max = base["phy_rssi_dbm_max"]
    add_max = addition["phy_rssi_dbm_max"]
    if add_max is not None:
        rssi_max = int(add_max) if rssi_max is None else max(int(rssi_max), int(add_max))

    return {
        "rrc_mib_0xb0c0": total_rrc,
        "phy_rssi_0xb112": total_phy,
        "phy_rssi_dbm_min": rssi_min,
        "phy_rssi_dbm_max": rssi_max,
    }


def inspect_ring_dlfs(ring_dir: str) -> Dict[str, object]:
    """Aggregate real-signal DLF counts across all ``.dlf`` files in ``ring_dir``."""
    totals = _empty_frame_stats()

    if os.path.isdir(ring_dir):
        for name in sorted(os.listdir(ring_dir)):
            if not name.endswith(".dlf"):
                continue
            path = os.path.join(ring_dir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            totals = merge_frame_stats(totals, inspect_dlf_file(path))

    return totals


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

    _CANDIDATE_BINARIES: Tuple[str, ...] = ("iptables", "iptables-legacy")
    _MAX_REMOVE_ATTEMPTS: int = 16
    _RULE_COMMENT: str = "ghost-deck-diag-guard"

    def __init__(self, port: int, enabled: bool = True) -> None:
        self.port = port
        self.enabled = enabled
        self.active = False
        self.last_error: Optional[str] = None
        self._binary: Optional[str] = None
        self._owned: bool = False
        self._tagged: bool = False

    def _resolve_candidates(self) -> List[str]:
        candidates: List[str] = []
        seen_realpaths: Set[str] = set()
        for name in self._CANDIDATE_BINARIES:
            resolved = shutil.which(name)
            if not resolved:
                continue
            real = os.path.realpath(resolved)
            if real in seen_realpaths:
                continue
            seen_realpaths.add(real)
            candidates.append(resolved)
        return candidates

    def _rule_args(
        self,
        action: str,
        binary: Optional[str] = None,
        tagged: bool = True,
    ) -> List[str]:
        exe = binary or self._binary or "iptables"
        args = [
            exe,
            action,
            "INPUT",
            "!",
            "-i",
            "lo",
            "-p",
            "tcp",
            "--dport",
            str(self.port),
        ]
        if tagged:
            args.extend(["-m", "comment", "--comment", self._RULE_COMMENT])
        args.extend(["-j", "DROP"])
        return args

    @staticmethod
    def _format_cmd_error(binary: str, res: subprocess.CompletedProcess) -> str:
        stderr_text = (res.stderr or b"").decode("utf-8", "replace").strip()
        if stderr_text:
            return f"{binary} exited with code {res.returncode}: {stderr_text[:256]}"
        return f"{binary} exited with code {res.returncode}"

    @staticmethod
    def _is_comment_match_error(res: subprocess.CompletedProcess) -> bool:
        stderr_lower = (res.stderr or b"").decode("utf-8", "replace").lower()
        if res.returncode == 2:
            return (
                "comment" in stderr_lower
                or "couldn't load match" in stderr_lower
                or "unknown option" in stderr_lower
            )
        if res.returncode == 1:
            return (
                "no chain/target/match by that name" in stderr_lower
                or "couldn't load match" in stderr_lower
                or "xt_comment" in stderr_lower
            )
        return False

    @staticmethod
    def _run_iptables(
        args: List[str],
        candidate: str,
        errors: List[str],
    ) -> Optional[subprocess.CompletedProcess]:
        try:
            return subprocess.run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            errors.append(f"{candidate} timed out after {exc.timeout}s")
            return None
        except OSError as exc:
            errors.append(f"{candidate} execution failed: {exc}")
            return None

    def install(self) -> bool:
        self.active = False
        self.last_error = None
        self._binary = None
        self._owned = False
        self._tagged = False
        if not self.enabled:
            return False

        candidates = self._resolve_candidates()
        if not candidates:
            self.last_error = "iptables / iptables-legacy binary not found in PATH"
            return False

        errors: List[str] = []
        for candidate in candidates:
            tagged_check = self._run_iptables(
                self._rule_args("-C", binary=candidate, tagged=True),
                candidate,
                errors,
            )
            if tagged_check is None:
                continue

            if tagged_check.returncode == 0:
                self._binary = candidate
                self.active = True
                self._owned = True
                self._tagged = True
                return True

            comment_supported = True
            if self._is_comment_match_error(tagged_check):
                comment_supported = False
            elif tagged_check.returncode != 1:
                errors.append(self._format_cmd_error(candidate, tagged_check))
                continue

            untagged_check = self._run_iptables(
                self._rule_args("-C", binary=candidate, tagged=False),
                candidate,
                errors,
            )
            if untagged_check is None:
                continue

            if untagged_check.returncode == 0:
                self._binary = candidate
                self.active = True
                self._owned = False
                self._tagged = False
                return True

            if untagged_check.returncode != 1:
                errors.append(self._format_cmd_error(candidate, untagged_check))
                continue

            if comment_supported:
                ins_res = self._run_iptables(
                    self._rule_args("-I", binary=candidate, tagged=True),
                    candidate,
                    errors,
                )
                if ins_res is None:
                    continue
                if ins_res.returncode == 0:
                    self._binary = candidate
                    self.active = True
                    self._owned = True
                    self._tagged = True
                    return True
                if not self._is_comment_match_error(ins_res):
                    errors.append(self._format_cmd_error(candidate, ins_res))
                    continue

            ins_untagged = self._run_iptables(
                self._rule_args("-I", binary=candidate, tagged=False),
                candidate,
                errors,
            )
            if ins_untagged is None:
                continue

            if ins_untagged.returncode == 0:
                self._binary = candidate
                self.active = True
                self._owned = True
                self._tagged = False
                return True

            errors.append(self._format_cmd_error(candidate, ins_untagged))

        self.last_error = (
            "; ".join(errors) if errors else "iptables guard installation failed"
        )
        return False

    def remove(self) -> None:
        if not self.active:
            return
        binary = self._binary
        owned = self._owned
        tagged = self._tagged
        try:
            if not owned or not binary:
                return
            if tagged:
                for _ in range(self._MAX_REMOVE_ATTEMPTS):
                    check_res = subprocess.run(
                        self._rule_args("-C", binary=binary, tagged=True),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                    )
                    if check_res.returncode != 0:
                        break
                    del_res = subprocess.run(
                        self._rule_args("-D", binary=binary, tagged=True),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                    )
                    if del_res.returncode != 0:
                        break
            else:
                subprocess.run(
                    self._rule_args("-D", binary=binary, tagged=False),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self.active = False
            self._binary = None
            self._owned = False
            self._tagged = False


class StandaloneDiagProbe:
    """Orchestrates the isolated ``adb_bridge`` + QCSuper untethered DIAG probe."""

    def __init__(
        self,
        config: ProbeConfig,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.config = config
        self.env = os.environ if env is None else env
        self._lock_fd: Optional[int] = None
        self._stop_event = threading.Event()
        self._children: List[subprocess.Popen] = []
        self._children_lock = threading.Lock()
        self._iptables_guard = _IptablesLoopbackGuard(
            port=config.tcp_port,
            enabled=config.enable_iptables_guard,
        )
        self._captured_frames: Dict[str, object] = _empty_frame_stats()
        self._bridge_log_path: Optional[str] = None
        self._bridge_reader_thread: Optional[threading.Thread] = None

    def _register_child(self, proc: subprocess.Popen) -> None:
        with self._children_lock:
            self._children.append(proc)
        if self._stop_event.is_set():
            terminate_process_group(proc)

    def _cleanup_children(self) -> None:
        with self._children_lock:
            children = list(self._children)
            self._children.clear()
        for proc in reversed(children):
            terminate_process_group(proc)
        reader = self._bridge_reader_thread
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)
        self._bridge_reader_thread = None

    def request_stop(self, signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()

    def _communicate_interruptible(
        self,
        proc: subprocess.Popen,
        timeout: float,
        input_bytes: Optional[bytes] = None,
        poll_interval: float = 0.1,
    ) -> Optional[bytes]:
        """Wait for ``proc.communicate()`` in short slices so ``_stop_event`` interrupts promptly."""
        deadline = time.monotonic() + max(0.0, timeout)
        pending_input = input_bytes
        while True:
            if self._stop_event.is_set():
                terminate_process_group(proc)
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                terminate_process_group(proc)
                return None
            slice_timeout = min(poll_interval, remaining)
            try:
                out_bytes, _ = proc.communicate(
                    input=pending_input,
                    timeout=slice_timeout,
                )
                return out_bytes or b""
            except subprocess.TimeoutExpired:
                pending_input = None

    def _wait_for_bridge_ready(self, proc: subprocess.Popen) -> bool:
        """Wait for adb_bridge readiness banner or loopback TCP listen, logging bridge output."""
        ready_event = threading.Event()
        bridge_log_path: Optional[str] = None
        log_cap_bytes = (
            self.config.ring_cap_bytes
            if self.config.ring_cap_bytes > 0
            else 10 * 1024 * 1024
        )
        if not self.config.quiet:
            log_dir = self._resolve_capture_log_dir()
            try:
                os.makedirs(log_dir, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
                candidate = os.path.join(log_dir, f"adb_bridge_{ts}.log")
                if not os.path.islink(candidate):
                    bridge_log_path = candidate
            except OSError:
                bridge_log_path = None
        self._bridge_log_path = bridge_log_path

        def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            log_fh = None
            bytes_written = 0
            if bridge_log_path is not None:
                try:
                    log_fh = open(bridge_log_path, "wb")
                except OSError:
                    log_fh = None
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    if log_fh is not None and bytes_written < log_cap_bytes:
                        try:
                            chunk = raw_line[: max(0, log_cap_bytes - bytes_written)]
                            if chunk:
                                log_fh.write(chunk)
                                log_fh.flush()
                                bytes_written += len(chunk)
                        except OSError:
                            pass
                    line = raw_line.decode("utf-8", "replace").strip()
                    if DEFAULT_BRIDGE_READY_BANNER in line:
                        ready_event.set()
            except OSError:
                pass
            finally:
                if log_fh is not None:
                    try:
                        log_fh.close()
                    except OSError:
                        pass

        reader = threading.Thread(target=_drain_stdout, daemon=True)
        self._bridge_reader_thread = reader
        reader.start()

        if self._stop_event.is_set():
            return False

        deadline = time.monotonic() + self.config.bridge_ready_timeout
        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return False
            if proc.poll() is not None:
                return False
            bind_info = inspect_tcp_listeners(
                self.config.tcp_port,
                proc_root=self.config.proc_root,
            )
            if bind_info["non_loopback_listeners"]:
                return False
            if ready_event.is_set():
                return True
            if self._tcp_port_open(self.config.tcp_host, self.config.tcp_port):
                return True
            time.sleep(0.1)
        if self._stop_event.is_set():
            return False
        bind_info = inspect_tcp_listeners(
            self.config.tcp_port,
            proc_root=self.config.proc_root,
        )
        if bind_info["non_loopback_listeners"]:
            return False
        return ready_event.is_set() or self._tcp_port_open(
            self.config.tcp_host, self.config.tcp_port
        )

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
        if self._stop_event.is_set():
            return verify_dms_info_output("")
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
        out_bytes = self._communicate_interruptible(
            proc,
            timeout=self.config.info_timeout,
        )
        if out_bytes is None:
            return verify_dms_info_output("")
        return verify_dms_info_output(out_bytes.decode("utf-8", "replace"))

    def _resolve_capture_log_dir(self) -> str:
        if self.config.log_dir:
            return os.path.abspath(self.config.log_dir)
        return os.path.abspath(self.config.ring_dir)

    def _run_capture_window(self) -> Tuple[str, str, int]:
        os.makedirs(self.config.ring_dir, exist_ok=True)
        log_dir = self._resolve_capture_log_dir()
        if not self.config.quiet:
            os.makedirs(log_dir, exist_ok=True)
        custom_log_dir = (
            not self.config.quiet
            and os.path.realpath(log_dir) != os.path.realpath(self.config.ring_dir)
        )

        self._captured_frames = _empty_frame_stats()
        cwd = os.path.dirname(os.path.abspath(self.config.qcsuper_script))
        trimmed = 0
        deadline = time.monotonic() + self.config.capture_seconds
        window_idx = 0
        pcap_path = ""
        dlf_path = ""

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
            log_path: Optional[str] = None
            if self.config.quiet:
                stdout_target: object = subprocess.DEVNULL
            else:
                log_path = os.path.join(log_dir, f"qcsuper_{ts}_{window_idx}.log")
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

            active_paths = {pcap_path, dlf_path}
            if log_path is not None:
                active_paths.add(log_path)
            rotated_early = False
            while time.monotonic() < deadline:
                if self._stop_event.is_set():
                    break
                if proc.poll() is not None:
                    break
                trimmed += trim_ring(
                    self.config.ring_dir,
                    self.config.ring_cap_bytes,
                    exclude_paths=active_paths,
                )
                if custom_log_dir and self.config.ring_cap_bytes >= 0:
                    log_budget = max(
                        0,
                        self.config.ring_cap_bytes - ring_size_bytes(self.config.ring_dir),
                    )
                    trimmed += trim_capture_logs(
                        log_dir,
                        log_budget,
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
            self._captured_frames = merge_frame_stats(
                self._captured_frames,
                inspect_dlf_file(dlf_path),
            )
            trimmed += trim_ring(self.config.ring_dir, self.config.ring_cap_bytes)
            if custom_log_dir and self.config.ring_cap_bytes >= 0:
                log_budget = max(
                    0,
                    self.config.ring_cap_bytes - ring_size_bytes(self.config.ring_dir),
                )
                trimmed += trim_capture_logs(log_dir, log_budget)

            if not rotated_early or time.monotonic() >= deadline:
                break
            window_idx += 1

        return pcap_path, dlf_path, trimmed

    def _run_readonly_efs_probe(self) -> Dict[str, object]:
        validated = validate_readonly_efs_commands(self.config.efs_commands)
        if self._stop_event.is_set():
            return {
                "enabled": True,
                "verified": False,
                "commands": validated,
                "output_excerpt": "",
            }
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
        out_bytes = self._communicate_interruptible(
            proc,
            timeout=self.config.efs_timeout,
            input_bytes=script.encode("utf-8"),
        )
        if out_bytes is None:
            text = ""
            ok = False
        else:
            text = out_bytes.decode("utf-8", "replace")
            ok = proc.returncode == 0 and bool(text.strip())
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
            return 0, report

        # Validate EFS commands up front before touching lockfiles or hardware.
        if self.config.efs_probe:
            validate_readonly_efs_commands(self.config.efs_commands)

        # 2. Non-blocking exclusive lockfile.
        self._lock_fd = acquire_exclusive_lock(self.config.lockfile)
        if self._lock_fd is None:
            report = _base_report("STANDBY", "LOCKFILE_CONTENDED", self.config)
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

            # 5. Stage vendored ARM64 adb_bridge binary in a verified 0700 directory
            #    and verify source/manifest freshness immediately before launch.
            bridge_freshness: Dict[str, object]
            try:
                if self.config.verify_bridge_freshness:
                    staged_bin = stage_adb_bridge(
                        self.config.bridge_src, self.config.bridge_dst
                    )
                    manifest_path, source_path = _resolve_bridge_sidecar_paths(
                        self.config.bridge_src
                    )
                    freshness_info = _verify_staged_binary(
                        staged_bin,
                        manifest_path=manifest_path,
                        source_path=source_path,
                    )
                    bridge_freshness = freshness_info or {
                        "verified": True,
                        "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
                    }
                else:
                    staged_bin = stage_adb_bridge(
                        self.config.bridge_src,
                        self.config.bridge_dst,
                        verify_freshness=False,
                    )
                    _verify_staged_binary(staged_bin, verify_freshness=False)
                    bridge_freshness = {
                        "verified": False,
                        "skipped": True,
                        "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
                    }
            except BridgeFreshnessError as exc:
                report = _base_report("FAIL", "STALE_ADB_BRIDGE", self.config)
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                report["bridge_freshness"] = {
                    "verified": False,
                    "error": str(exc),
                    "ndk_rebuild_cmd": ADB_BRIDGE_NDK_REBUILD_CMD,
                }
                write_report(report, self.config.report_path)
                return 1, report

            if self._stop_event.is_set():
                report = _base_report("STOPPED", "TERMINATED", self.config)
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                report["bridge_freshness"] = bridge_freshness
                write_report(report, self.config.report_path)
                return 0, report

            bridge_cmd = list(self.config.bridge_cmd_prefix) + [staged_bin]
            bridge_proc = subprocess.Popen(
                bridge_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._register_child(bridge_proc)

            bridge_ready = self._wait_for_bridge_ready(bridge_proc)
            bind_check = inspect_tcp_listeners(
                self.config.tcp_port,
                proc_root=self.config.proc_root,
            )
            if bind_check["non_loopback_listeners"]:
                terminate_process_group(bridge_proc)
                report = _base_report("FAIL", "BRIDGE_NON_LOOPBACK_BIND", self.config)
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                report["exposure_guard"]["loopback_bind_verified"] = False
                report["exposure_guard"]["listening_addresses"] = list(
                    bind_check["listening_addresses"]
                )
                report["exposure_guard"]["non_loopback_listeners"] = list(
                    bind_check["non_loopback_listeners"]
                )
                report["bridge_freshness"] = bridge_freshness
                write_report(report, self.config.report_path)
                return 1, report

            if not bridge_ready:
                status = "STOPPED" if self._stop_event.is_set() else "FAIL"
                reason = "TERMINATED" if self._stop_event.is_set() else "BRIDGE_NOT_READY"
                report = _base_report(status, reason, self.config)
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                report["exposure_guard"]["loopback_bind_verified"] = bool(
                    bind_check["loopback_bind_verified"]
                )
                report["bridge_freshness"] = bridge_freshness
                write_report(report, self.config.report_path)
                return (0 if status == "STOPPED" else 1), report

            # 7. Verify DMS --info handshake (MSM8953 + MPSS).
            dms_info = self._run_dms_info()
            if self._stop_event.is_set():
                report = _base_report("STOPPED", "TERMINATED", self.config)
                report["dms_info"] = dms_info
                report["exposure_guard"]["iptables_guard_active"] = guard_active
                report["exposure_guard"]["loopback_bind_verified"] = bool(
                    bind_check["loopback_bind_verified"]
                )
                if bind_check["listening_addresses"]:
                    report["exposure_guard"]["listening_addresses"] = list(
                        bind_check["listening_addresses"]
                    )
                report["bridge_freshness"] = bridge_freshness
                write_report(report, self.config.report_path)
                return 0, report

            # 8. Capture DLF + PCAP into size-capped lab ring.
            _, _, trimmed = self._run_capture_window()
            frames = dict(self._captured_frames)

            # 9. Optional read-only EFS2 probe.
            efs_result: Dict[str, object] = {
                "enabled": self.config.efs_probe,
                "verified": False,
                "commands": [],
                "output_excerpt": "",
            }
            if self.config.efs_probe and not self._stop_event.is_set():
                efs_result = self._run_readonly_efs_probe()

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
                status = "PASS" if real_signal_ok else "FAIL"
                reason = "REAL_SIGNAL_VERIFIED" if real_signal_ok else "MISSING_REAL_SIGNAL"
                exit_code = 0 if real_signal_ok else 1

            report = _base_report(status, reason, self.config)
            report["dms_info"] = dms_info
            report["frames"] = frames
            report["efs_probe"] = efs_result
            report["exposure_guard"]["iptables_guard_active"] = guard_active
            report["exposure_guard"]["loopback_bind_verified"] = bool(
                bind_check["loopback_bind_verified"]
            )
            if bind_check["listening_addresses"]:
                report["exposure_guard"]["listening_addresses"] = list(
                    bind_check["listening_addresses"]
                )
            report["bridge_freshness"] = bridge_freshness
            report["bridge_log_path"] = self._bridge_log_path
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
        "--skip-bridge-freshness-check",
        action="store_true",
        help=(
            "Skip adb_bridge manifest/source freshness verification "
            "(test-only override for custom --bridge-src stubs)."
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Redirect QCSuper capture logs to DEVNULL instead of per-window log files.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for per-window QCSuper capture logs (defaults to ring dir).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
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
        verify_bridge_freshness=not args.skip_bridge_freshness_check,
        quiet=args.quiet,
        log_dir=args.log_dir,
    )
    probe = StandaloneDiagProbe(config)
    code, report = probe.run()
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
